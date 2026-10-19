"""Load test: measure end-to-end crawl throughput against a local target.

Runs the FULL pipeline (fetch -> extract -> validate -> store) against a
local aiohttp target serving N unique article pages, in either mode:

  memory  single in-process worker (default)
  arq     Redis-backed distributed queue with K worker subprocesses

Usage:
  uv run python scripts/load_test.py --urls 2000 --backend memory
  uv run python scripts/load_test.py --urls 2000 --backend arq --workers 4

This is the litmus-test (b) tool: the SAME code and configs scale from
100 URLs/day to 1M/day by raising rate limits, worker counts, and
deployment size — no code changes.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import subprocess
import sys
import tempfile
import time
from pathlib import Path

from aiohttp import web

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

TARGET_PORT = 8770

HTML = """<!DOCTYPE html><html><head>
<script type="application/ld+json">
{{"@context": "https://schema.org", "@graph": [
  {{"@type": "Article", "headline": "Article {n}",
   "datePublished": "2026-01-15",
   "author": {{"@type": "Person", "name": "Load Test"}}}}
]}}
</script></head><body><article data-id="{n}">
<h1>Article {n}</h1><div class="content">Body {n}</div>
</article></body></html>"""

SITE_YAML = """
slug: load-test-site
name: Load Test
version: 1
schema_version: 1
base_url: http://127.0.0.1:{port}
urls: [{urls}]
crawl_interval_seconds: 86400
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Article'].headline | [0]"
      - kind: css
        selector: "article h1"
  - name: body
    type: str
    required: true
    strategies:
      - kind: css
        selector: ".content"
rate_limit:
  bucket: {rate: 1000.0, burst: 500}
  aimd:
    initial_concurrency: 10
    max_concurrency: 100
    window_requests: 100
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
"""


def build_target_app(num_urls: int) -> web.Application:
    app = web.Application()

    async def article(request: web.Request) -> web.Response:
        n = request.match_info["n"]
        content = HTML.format(n=n).encode()
        etag = f'"{hashlib.sha256(content).hexdigest()}"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304)
        return web.Response(
            body=content, content_type="text/html", headers={"ETag": etag}
        )

    app.router.add_get("/articles/{n}", article)
    return app


async def start_target(num_urls: int) -> web.AppRunner:
    runner = web.AppRunner(build_target_app(num_urls), access_log=None)
    await runner.setup()
    await web.TCPSite(runner, "127.0.0.1", TARGET_PORT).start()
    return runner


def write_site_config(num_urls: int) -> Path:
    urls = ",\n  ".join(f'"http://127.0.0.1:{TARGET_PORT}/articles/{i}"' for i in range(num_urls))
    content = SITE_YAML.replace("{port}", str(TARGET_PORT)).replace("{urls}", urls)
    path = Path(tempfile.mkdtemp()) / "load-test-site.yaml"
    path.write_text(content)
    return path


async def run_memory_worker(config_path: Path, timeout_s: float) -> None:
    from spiderforge.config.settings import Settings
    from spiderforge.main import build_stack
    from spiderforge.pipeline import Scheduler

    settings = Settings(config_dir=config_path.parent, database_url=DB_URL)
    stack = build_stack(settings)
    scheduler = Scheduler(stack.registry, stack.queue, stack.storage, interval_s=30.0)
    await stack.browser_pool.start()
    # Seed everything, then run the worker until the queue drains.
    await scheduler.tick()
    worker_task = asyncio.create_task(stack.worker.run())

    async def _drain() -> None:
        while True:
            if await stack.queue.size() == 0:
                break
            await asyncio.sleep(0.5)

    try:
        await asyncio.wait_for(_drain(), timeout=timeout_s)
    except TimeoutError:
        pass
    finally:
        worker_task.cancel()
        await stack.browser_pool.stop()
        await stack.client.aclose()
        await stack.engine.dispose()


def run_arq_worker_subprocess(config_dir: str, worker_id: int) -> subprocess.Popen:
    code = f"""
import asyncio, sys
sys.path.insert(0, {str(Path(__file__).resolve().parent.parent / 'src')!r})
from spiderforge.config.settings import Settings
from spiderforge.main import build_stack
from spiderforge.queue.arq_backend import build_arq_worker, make_crawl_function

async def main():
    settings = Settings(config_dir={config_dir!r}, database_url={DB_URL!r},
                        queue_backend='arq')
    stack = build_stack(settings)
    await stack.browser_pool.start()
    worker = build_arq_worker(settings.redis_url,
                              make_crawl_function(stack.worker.process),
                              concurrency=4)
    await worker.async_run()

asyncio.run(main())
"""
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


DB_URL = "postgresql+asyncpg://spiderforge:spiderforge@localhost:5432/spiderforge_loadtest"


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--urls", type=int, default=1000)
    parser.add_argument("--backend", choices=["memory", "arq"], default="memory")
    parser.add_argument("--workers", type=int, default=2)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args()

    import asyncpg

    sys_conn = await asyncpg.connect("postgresql://spiderforge:spiderforge@localhost:5432/postgres")
    # Stale connections from previous runs would make DROP DATABASE block forever.
    await sys_conn.execute(
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = 'spiderforge_loadtest' AND pid <> pg_backend_pid()"
    )
    await sys_conn.execute("DROP DATABASE IF EXISTS spiderforge_loadtest")
    await sys_conn.execute("CREATE DATABASE spiderforge_loadtest")
    await sys_conn.close()

    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    ini = Path(__file__).resolve().parent.parent / "alembic.ini"  # noqa: ASYNC240 - script, blocking is fine
    cfg = AlembicConfig(str(ini))
    cfg.set_main_option("sqlalchemy.url", DB_URL)
    alembic_command.upgrade(cfg, "head")

    target = await start_target(args.urls)
    config_path = write_site_config(args.urls)
    print(f"target: {args.urls} urls on :{TARGET_PORT}, backend={args.backend}")

    t0 = time.monotonic()
    if args.backend == "memory":
        await run_memory_worker(config_path, timeout_s=args.timeout)
    else:
        procs = [
            run_arq_worker_subprocess(str(config_path.parent), i)
            for i in range(args.workers)
        ]
        from spiderforge.config.settings import Settings
        from spiderforge.main import build_stack
        from spiderforge.pipeline import Scheduler

        settings = Settings(config_dir=config_path.parent, database_url=DB_URL,
                            queue_backend="arq")
        stack = build_stack(settings)
        scheduler = Scheduler(stack.registry, stack.queue, stack.storage)
        await scheduler.tick()
        deadline = time.monotonic() + args.timeout
        while time.monotonic() < deadline:
            remaining = await stack.queue.size()
            if remaining == 0:
                break
            await asyncio.sleep(0.5)
        for p in procs:
            p.terminate()
            p.wait()

    elapsed = time.monotonic() - t0

    conn = await asyncpg.connect(DB_URL.replace("+asyncpg", ""))
    stored = await conn.fetchval("SELECT count(*) FROM records")
    states = await conn.fetchval("SELECT count(*) FROM crawl_state WHERE content_hash IS NOT NULL")
    await conn.close()

    rate = states / elapsed if elapsed else 0
    print("=" * 60)
    print(f"  elapsed:      {elapsed:.1f}s")
    print(f"  pages fetched:{states} / {args.urls}")
    print(f"  records:      {stored}")
    print(f"  throughput:   {rate:.1f} urls/s")
    print(f"  (={rate * 86400:,.0f} urls/day at this rate, this host, "
          f"{args.workers} workers)")
    print("=" * 60)

    await target.cleanup()


if __name__ == "__main__":
    asyncio.run(main())
