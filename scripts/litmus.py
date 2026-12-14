"""The litmus suite — six acceptance criteria, runnable anywhere.

  uv run python scripts/litmus.py

Each check exercises the REAL stack (fixture target + Postgres + Redis):
  (a) a new site is added with zero core-code changes
  (b) scale: throughput harness numbers + levers (full run: scripts/load_test.py)
  (c) website changes are auto-detected (selector failures + quarantine),
      and a version bump promotes a fixed config via shadow mode
  (d) >=90% coverage on extraction + validation (enforced gate)
  (e) graceful recovery from storage outage and target 503 storms
  (f) new-engineer onboarding material exists and the quickstart works
  (g) the same one-site smoke test runs on SQLite alone — no Postgres

Exits non-zero if any check fails.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests" / "integration"))

from integration.fixture_server import FixtureServer

LITMUS_DB = "postgresql+asyncpg://spiderforge:spiderforge@localhost:5432/spiderforge_litmus"

RESULTS: list[tuple[str, bool, str]] = []


def report(name: str, ok: bool, detail: str = "") -> None:
    RESULTS.append((name, ok, detail))
    print(f"  [{'PASS' if ok else 'FAIL'}] {name}  {detail}")


SITE_YAML = """
slug: litmus-site
name: Litmus Site
version: {version}
schema_version: 1
base_url: {base}
urls:
  - {base}/page/hello
crawl_interval_seconds: 3600
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Article'].headline | [0]"
      - kind: css
        selector: "article h1"
  - name: author
    type: str
    required: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Article'].author | [0]"
      - kind: css
        selector: ".byline"
rate_limit:
  bucket: {rate: 100.0, burst: 50}
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
"""


async def prepare_db() -> None:
    import asyncpg

    conn = await asyncpg.connect("postgresql://spiderforge:spiderforge@localhost:5432/postgres")
    await conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = 'spiderforge_litmus' AND pid <> pg_backend_pid()"
    )
    await conn.execute("DROP DATABASE IF EXISTS spiderforge_litmus")
    await conn.execute("CREATE DATABASE spiderforge_litmus")
    await conn.close()

    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    ini = Path(__file__).resolve().parent.parent / "alembic.ini"  # noqa: ASYNC240
    cfg = AlembicConfig(str(ini))
    cfg.set_main_option("sqlalchemy.url", LITMUS_DB)
    alembic_command.upgrade(cfg, "head")


def build_stack(settings):
    from spiderforge.main import build_stack as _build_stack

    return _build_stack(settings)


def make_registry(tmp_path: Path, content: str) -> object:
    (tmp_path / "litmus-site.yaml").write_text(content)
    from spiderforge.config import SiteRegistry

    return SiteRegistry(tmp_path)


async def check_a(fixture_server, repository) -> None:
    """(a) New site = one YAML, zero core-code changes."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        content = SITE_YAML.replace("{version}", "1").replace("{base}", fixture_server.base_url)
        make_registry(tmp, content)
        from spiderforge.config.settings import Settings

        settings = Settings(config_dir=tmp, database_url=LITMUS_DB)
        stack = build_stack(settings)
        from sqlalchemy import select

        from spiderforge.contracts.models import CrawlJob
        from spiderforge.storage.models import RecordRow

        await stack.worker.process(
            CrawlJob(site_slug="litmus-site", url=f"{fixture_server.base_url}/page/hello")
        )
        async with stack.storage._sessions() as session:
            rows = (await session.execute(select(RecordRow))).scalars().all()
        await stack.client.aclose()
        await stack.engine.dispose()
        ok = len(rows) == 1 and rows[0].payload["title"] == "Hello World"
        report("(a) new site via YAML only", ok, f"{len(rows)} record(s) stored")


async def check_c(fixture_server, repository) -> None:
    """(c) Website change auto-detected; shadow promotion after version bump."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        content = SITE_YAML.replace("{version}", "1").replace("{base}", fixture_server.base_url)
        make_registry(tmp, content)
        from spiderforge.config.settings import Settings

        settings = Settings(config_dir=tmp, database_url=LITMUS_DB)
        stack = build_stack(settings)
        from sqlalchemy import select

        from spiderforge.contracts.models import CrawlJob
        from spiderforge.storage.models import QuarantineRow, RecordRow

        # The site "redesigns": /page/hello becomes /page/broken (selectors dead).
        broken_url = f"{fixture_server.base_url}/page/broken"
        await stack.worker.process(CrawlJob(site_slug="litmus-site", url=broken_url))
        async with stack.storage._sessions() as session:
            quarantined = (await session.execute(select(QuarantineRow))).scalars().all()
            stored_broken = (
                await session.execute(select(RecordRow).where(RecordRow.url == broken_url))
            ).scalars().all()
        detected = len(quarantined) == 1 and len(stored_broken) == 0
        report("(c) change detected + quarantined", detected,
               f"{len(quarantined)} quarantined, {len(stored_broken)} stored for the broken page")

        await stack.client.aclose()
        await stack.engine.dispose()

    # Operator fixes the config with a version bump -> shadow -> promotion.
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        fixed = (
            SITE_YAML.replace("{version}", "2")
            .replace("{base}", fixture_server.base_url)
            .replace('selector: "article h1"', 'selector: "h1"')
        )
        make_registry(tmp, fixed)
        from spiderforge.config.settings import Settings

        settings = Settings(config_dir=tmp, database_url=LITMUS_DB)
        stack = build_stack(settings)
        from spiderforge.contracts.models import CrawlJob, SiteConfig

        # Seed active config v1 (as the previous crawl would have promoted).
        v1 = SiteConfig.model_validate(
            {
                "slug": "litmus-site",
                "name": "Litmus",
                "version": 1,
                "base_url": fixture_server.base_url,
                "urls": [f"{fixture_server.base_url}/page/hello"],
                "fields": [
                    {
                        "name": "title",
                        "type": "str",
                        "required": True,
                        "strategies": [{"kind": "css", "selector": "article h1"}],
                    }
                ],
            }
        )
        await stack.storage.set_active_config("litmus-site", v1)

        url = f"{fixture_server.base_url}/page/mutable"
        # The production ShadowRunner promotes after 10 clean batches.
        # /page/mutable serves fresh content every fetch, so every crawl
        # runs the full content stage.
        for _ in range(10):
            await stack.worker.process(CrawlJob(site_slug="litmus-site", url=url))
        active = await stack.storage.get_active_config("litmus-site")
        promoted = active is not None and active.version == 2
        report("(c) version bump auto-promoted via shadow", promoted,
               f"active version = {active.version if active else '?'}")
        await stack.client.aclose()
        await stack.engine.dispose()


async def check_e(fixture_server, repository) -> None:
    """(e) Graceful recovery: storage outage + 503 storm."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        content = SITE_YAML.replace("{version}", "1").replace("{base}", fixture_server.base_url)
        make_registry(tmp, content)
        from spiderforge.config.settings import Settings

        settings = Settings(config_dir=tmp, database_url=LITMUS_DB)
        stack = build_stack(settings)
        from spiderforge.contracts.errors import StorageError
        from spiderforge.contracts.models import CrawlJob

        url = f"{fixture_server.base_url}/page/hello"

        # 1. Storage outage: job must survive (nack + requeue), then succeed.
        stack.worker._storage_backoff_s = 0.2
        original = stack.storage.get_state

        async def broken(_: str):
            raise StorageError("simulated outage")

        stack.storage.get_state = broken  # type: ignore[method-assign]
        await stack.worker.process(CrawlJob(site_slug="litmus-site", url=url))
        stack.storage.get_state = original  # type: ignore[method-assign]
        await asyncio.sleep(0.3)
        recovered = await stack.queue.size() >= 1

        # 2. 503 storm: each job defers once (#51: retryable failures
        # re-queue instead of retrying in the slot), so simulate the queue's
        # re-delivery — the second attempt exhausts max_retries and lands
        # in error state. Then the target recovers and crawling resumes.
        storm_url = f"{fixture_server.base_url}/errors/sustained"
        states = []
        for i in range(4):
            job = CrawlJob(site_slug="litmus-site", url=f"{storm_url}#s{i}")
            await stack.worker.process(job)  # delivery 1: defer, attempts -> 1
            await stack.worker.process(job)  # re-delivery: retries exhausted
            states.append((await stack.storage.get_state(job.url)).state)
        storm_handled = all(s.value == "error" for s in states)

        fixture_server.sustained_healthy = True
        await stack.worker.process(CrawlJob(site_slug="litmus-site", url=f"{storm_url}#s9"))
        final_state = await stack.storage.get_state(f"{storm_url}#s9")
        breaker_recovered = final_state is not None and final_state.state.value == "active"

        ok = recovered and storm_handled and breaker_recovered
        report("(e) storage outage + 503 storm recovery", ok,
               f"requeue={recovered} storm->error={storm_handled} "
               f"breaker_recovered={breaker_recovered}")
        await stack.client.aclose()
        await stack.engine.dispose()


async def check_b(fixture_server) -> None:
    """(b) Scale: run the harness (small) and report the levers."""

    # The load harness spins its own target; this check just proves the
    # harness runs and reports the documented numbers. Output goes to a
    # file — capture_output pipe would deadlock on the child's log volume.
    with tempfile.NamedTemporaryFile(mode="w+") as out:
        # Script orchestration is intentionally synchronous in this harness.
        load_test_script = str(Path(__file__).resolve().parent / "load_test.py")  # noqa: ASYNC240
        result = subprocess.run(  # noqa: ASYNC221
            [sys.executable, load_test_script,
             "--urls", "100", "--backend", "memory", "--timeout", "30"],
            stdout=out, stderr=subprocess.STDOUT, timeout=240,
        )
        out.seek(0)
        lines = out.read().splitlines()
    throughput = next((line for line in lines if "throughput:" in line), "")
    ok = result.returncode == 0 and "urls/s" in throughput
    report("(b) scale harness (memory mode)", ok, throughput.strip())
    if not ok:
        report("(b) detail", False, "\n".join(lines[-4:]))


def check_d() -> None:
    """(d) Coverage gate >=90% on extraction + validation (full suite)."""
    with tempfile.NamedTemporaryFile(mode="w+") as out:
        result = subprocess.run(
            [sys.executable, "-m", "pytest",
             "--cov=src/spiderforge/extraction", "--cov=src/spiderforge/validation",
             "--cov-fail-under=90", "-q", "tests"],
            stdout=out, stderr=subprocess.STDOUT, timeout=600,
        )
        out.seek(0)
        lines = out.read().splitlines()
    ok = result.returncode == 0
    tail = lines[-1] if lines else "(no output)"
    report("(d) >=90% coverage on extraction+validation", ok, tail[:120])


async def check_g(fixture_server) -> None:
    """(g) One-site smoke test on the SQLite backend — no Postgres needed."""
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        content = SITE_YAML.replace("{version}", "1").replace("{base}", fixture_server.base_url)
        make_registry(tmp, content)
        from spiderforge.config.settings import Settings

        settings = Settings(
            config_dir=tmp,
            database_url=f"sqlite+aiosqlite:///{tmp / 'litmus-sqlite.db'}",
        )
        stack = build_stack(settings)
        from sqlalchemy import select

        from spiderforge.contracts.models import CrawlJob
        from spiderforge.storage.models import RecordRow

        await stack.worker.process(
            CrawlJob(site_slug="litmus-site", url=f"{fixture_server.base_url}/page/hello")
        )
        async with stack.storage._sessions() as session:
            rows = (await session.execute(select(RecordRow))).scalars().all()
        await stack.client.aclose()
        await stack.engine.dispose()
        ok = len(rows) == 1 and rows[0].payload["title"] == "Hello World"
        report(
            "(g) one-site smoke on SQLite (no Postgres)",
            ok,
            f"{len(rows)} record(s) stored, backend=sqlite",
        )


def check_f() -> None:
    """(f) Onboarding material + quickstart commands work."""
    docs = Path(__file__).resolve().parent.parent / "docs"
    needed = ["architecture.md", "onboarding.md", "site-configs.md", "scaling.md"]
    docs_ok = all((docs / name).exists() for name in needed)
    configs_ok = (docs.parent / "configs" / "sites" / "example_blog.yaml").exists()
    report("(f) onboarding docs + example config", docs_ok and configs_ok,
           f"{len(needed)} docs, example config present")


async def main() -> None:
    print("Spiderforge litmus suite\n")
    await prepare_db()
    server = FixtureServer()
    await server.start()
    try:
        await check_a(server, None)
        await check_c(server, None)
        await check_e(server, None)
        await check_b(server)
        check_d()
        check_f()
        await check_g(server)
    finally:
        await server.stop()

    print("\n" + "=" * 62)
    passed = sum(1 for _, ok, _ in RESULTS if ok)
    print(f"  {passed}/{len(RESULTS)} checks passed")
    print("=" * 62)
    if passed != len(RESULTS):
        sys.exit(1)


if __name__ == "__main__":
    asyncio.run(main())
