"""Raw-page retention: every fetched body is persisted for re-extraction.

One row per content version: identical bytes are never stored twice,
changed content appends a new version. Bodies are gzip at rest and
get_raw_page returns the exact original bytes. Retention cleanup keys on
fetched_at — the age of the captured version.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy import create_engine as create_sync_engine
from sqlalchemy import func, select, text

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob, CrawlStateEnum
from spiderforge.extraction import ExtractionEngine, SelectorHealthTracker
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage import SQLiteRepository
from spiderforge.storage.db import build_engine, build_session_factory, ensure_schema
from spiderforge.storage.models import RawPageRow
from spiderforge.validation import ContractValidator, QuarantineGate
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: raw-blog
name: Raw Blog
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/page/hello
crawl_interval_seconds: 3600
fields:
  - name: title
    type: str
    required: true
    is_business_key: true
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

# Same site, but raw retention disabled at the config level.
NO_RETAIN_YAML = SITE_YAML.replace(
    "crawl_interval_seconds: 3600",
    "crawl_interval_seconds: 3600\nretain_raw_html: false",
)


def _create_outbox_mirror(engine) -> None:
    """SQLite mirror of arachne's ingestion_outbox (its migration owns the
    table in prod). Same sync-pysqlite trick as ensure_schema: aiosqlite
    cannot run DDL synchronously."""
    sync_engine = create_sync_engine(engine.url.set(drivername="sqlite+pysqlite"))
    try:
        with sync_engine.begin() as conn:
            conn.execute(
                text(
                    "CREATE TABLE IF NOT EXISTS ingestion_outbox ("
                    "raw_pages_id INTEGER NOT NULL, status TEXT NOT NULL)"
                )
            )
    finally:
        sync_engine.dispose()


@pytest_asyncio.fixture
async def sqlite_repo(tmp_path: Path) -> SQLiteRepository:
    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path / 'spiderforge.db'}")
    ensure_schema(engine)
    _create_outbox_mirror(engine)
    repo = SQLiteRepository(build_session_factory(engine))
    yield repo
    await engine.dispose()


@pytest_asyncio.fixture
async def sqlite_repo_no_outbox(tmp_path: Path) -> SQLiteRepository:
    """Same repo, but without ingestion_outbox — the litmus/loadtest shape."""
    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path / 'spiderforge.db'}")
    ensure_schema(engine)
    repo = SQLiteRepository(build_session_factory(engine))
    yield repo
    await engine.dispose()


async def _raw_page_id(repo, url: str, content_hash: str) -> int:
    async with repo._sessions() as session:  # test-introspection only
        return await session.scalar(
            select(RawPageRow.id).where(
                RawPageRow.url == url,
                RawPageRow.content_hash == content_hash,
            )
        )


async def _set_outbox_status(repo, raw_page_id: int, status: str) -> None:
    """Attach one outbox row to a raw page — the arachne trigger's job in
    prod. Test-introspection only."""
    async with repo._sessions() as session:
        await session.execute(
            text(
                "INSERT INTO ingestion_outbox (raw_pages_id, status) "
                "VALUES (:raw_pages_id, :status)"
            ),
            {"raw_pages_id": raw_page_id, "status": status},
        )
        await session.commit()


def make_worker(repository, registry, http_client):
    limiter = build_limiter(registry.all())
    fetcher = StaticFetcher(http_client)
    health = SelectorHealthTracker(repository)
    engine = ExtractionEngine(health=health)
    validator = ContractValidator(repository)
    gate = QuarantineGate(repository)
    stage = ExtractValidateStoreStage(repository, engine, validator, gate)
    queue = MemoryQueue()
    robots = RobotsCache(http_client)
    worker = CrawlWorker(
        queue,
        repository,
        limiter,
        registry,
        fetcher,
        robots,
        content_stage=stage,
        concurrency=1,
    )
    return worker


async def _raw_count(repo: SQLiteRepository) -> int:
    async with repo._sessions() as session:  # test-introspection only
        return int(await session.scalar(select(func.count()).select_from(RawPageRow)))


class TestRawPageRepository:
    async def test_round_trip_and_versioning(self, sqlite_repo: SQLiteRepository) -> None:
        body = b"<html>version one</html>"
        now = datetime.now(UTC)
        inserted = await sqlite_repo.save_raw_page(
            "s1", "https://x.test/p", now, "hash-1", "text/html", body
        )
        assert inserted is True

        # Same (url, content_hash): never stored twice, no data duplicated.
        again = await sqlite_repo.save_raw_page(
            "s1", "https://x.test/p", now, "hash-1", "text/html", body
        )
        assert again is False

        # Changed content: a new version is appended alongside the old one.
        v2 = b'<html>version two {"json": true}</html>'
        added = await sqlite_repo.save_raw_page(
            "s1", "https://x.test/p", now, "hash-2", "application/json", v2
        )
        assert added is True

        # The exact original bytes come back, for both versions.
        assert await sqlite_repo.get_raw_page("https://x.test/p", "hash-1") == (
            body,
            "text/html",
        )
        assert await sqlite_repo.get_raw_page("https://x.test/p", "hash-2") == (
            v2,
            "application/json",
        )
        assert await sqlite_repo.get_raw_page("https://x.test/p", "hash-9") is None

    async def test_retention_cleanup_keys_on_fetched_at(
        self, sqlite_repo: SQLiteRepository
    ) -> None:
        old = datetime.now(UTC) - timedelta(days=10)
        recent = datetime.now(UTC)
        await sqlite_repo.save_raw_page("s1", "https://x.test/old", old, "h-old", None, b"old")
        await sqlite_repo.save_raw_page("s1", "https://x.test/new", recent, "h-new", None, b"new")
        await _set_outbox_status(
            sqlite_repo, await _raw_page_id(sqlite_repo, "https://x.test/old", "h-old"), "COMMITTED"
        )
        await _set_outbox_status(
            sqlite_repo, await _raw_page_id(sqlite_repo, "https://x.test/new", "h-new"), "COMMITTED"
        )

        cutoff = datetime.now(UTC) - timedelta(days=3)
        deleted = await sqlite_repo.delete_raw_older_than(cutoff)
        assert deleted == 1
        assert await sqlite_repo.get_raw_page("https://x.test/old", "h-old") is None
        assert await sqlite_repo.get_raw_page("https://x.test/new", "h-new") == (b"new", None)

    @pytest.mark.parametrize(
        "status",
        ["PENDING", "PROCESSING", "UPLOADED", "VERIFIED", "RETRYING", "FAILED", "QUARANTINED"],
    )
    async def test_retention_keeps_pages_not_committed(
        self, sqlite_repo: SQLiteRepository, status: str
    ) -> None:
        # A page whose outbox row is not COMMITTED has no verified blob in
        # the archive yet — deleting it would destroy the only copy.
        old = datetime.now(UTC) - timedelta(days=10)
        await sqlite_repo.save_raw_page("s1", "https://x.test/old", old, "h-old", None, b"old")
        await _set_outbox_status(
            sqlite_repo, await _raw_page_id(sqlite_repo, "https://x.test/old", "h-old"), status
        )

        cutoff = datetime.now(UTC) - timedelta(days=3)
        deleted = await sqlite_repo.delete_raw_older_than(cutoff)
        assert deleted == 0
        assert await sqlite_repo.get_raw_page("https://x.test/old", "h-old") == (b"old", None)

    async def test_retention_deletes_after_quarantine_rearm(
        self, sqlite_repo: SQLiteRepository
    ) -> None:
        # Poisoned revision 0 was quarantined and re-armed; revision 1 made
        # it to the archive. Any-COMMITTED means the page is safe to drop.
        old = datetime.now(UTC) - timedelta(days=10)
        await sqlite_repo.save_raw_page("s1", "https://x.test/old", old, "h-old", None, b"old")
        page_id = await _raw_page_id(sqlite_repo, "https://x.test/old", "h-old")
        await _set_outbox_status(sqlite_repo, page_id, "QUARANTINED")
        await _set_outbox_status(sqlite_repo, page_id, "COMMITTED")

        cutoff = datetime.now(UTC) - timedelta(days=3)
        deleted = await sqlite_repo.delete_raw_older_than(cutoff)
        assert deleted == 1
        assert await sqlite_repo.get_raw_page("https://x.test/old", "h-old") is None

    async def test_retention_batches_per_call(
        self, sqlite_repo: SQLiteRepository
    ) -> None:
        old = datetime.now(UTC) - timedelta(days=10)
        for i in range(3):
            url = f"https://x.test/old-{i}"
            await sqlite_repo.save_raw_page("s1", url, old, f"h-old-{i}", None, b"old")
            await _set_outbox_status(
                sqlite_repo, await _raw_page_id(sqlite_repo, url, f"h-old-{i}"), "COMMITTED"
            )

        cutoff = datetime.now(UTC) - timedelta(days=3)
        first = await sqlite_repo.delete_raw_older_than(cutoff, limit=2)
        second = await sqlite_repo.delete_raw_older_than(cutoff, limit=2)
        third = await sqlite_repo.delete_raw_older_than(cutoff, limit=2)
        assert (first, second, third) == (2, 1, 0)

    async def test_retention_skips_when_outbox_missing(
        self, sqlite_repo_no_outbox: SQLiteRepository
    ) -> None:
        # Backends where arachne never created the outbox (litmus/loadtest,
        # bare SQLite) must skip retention instead of blind-deleting.
        old = datetime.now(UTC) - timedelta(days=10)
        await sqlite_repo_no_outbox.save_raw_page(
            "s1", "https://x.test/old", old, "h-old", None, b"old"
        )

        cutoff = datetime.now(UTC) - timedelta(days=3)
        deleted = await sqlite_repo_no_outbox.delete_raw_older_than(cutoff)
        assert deleted == 0
        assert await sqlite_repo_no_outbox.get_raw_page("https://x.test/old", "h-old") == (
            b"old",
            None,
        )


class TestRawPageRetentionPostgres:
    async def test_outbox_aware_delete_on_postgres(self, repository) -> None:
        # The prod dialect: catalog + privilege check and the EXISTS join
        # render as real Postgres SQL.
        old = datetime.now(UTC) - timedelta(days=10)
        await repository.save_raw_page("s1", "https://x.test/old", old, "h-old", None, b"old")
        await repository.save_raw_page("s1", "https://x.test/new", old, "h-new", None, b"new")
        await _set_outbox_status(
            repository,
            await _raw_page_id(repository, "https://x.test/old", "h-old"),
            "COMMITTED",
        )
        await _set_outbox_status(
            repository,
            await _raw_page_id(repository, "https://x.test/new", "h-new"),
            "PENDING",
        )

        cutoff = datetime.now(UTC) - timedelta(days=3)
        deleted = await repository.delete_raw_older_than(cutoff)
        assert deleted == 1
        assert await repository.get_raw_page("https://x.test/old", "h-old") is None
        assert await repository.get_raw_page("https://x.test/new", "h-new") == (b"new", None)


class TestRawPageEndToEnd:
    async def test_store_path_persists_raw_body(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "raw-blog.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/page/hello"
        await worker.process(CrawlJob(site_slug="raw-blog", url=url))

        state = await sqlite_repo.get_state(url)
        assert state is not None
        assert state.state == CrawlStateEnum.ACTIVE
        assert await _raw_count(sqlite_repo) == 1

        stored = await sqlite_repo.get_raw_page(url, state.content_hash)
        assert stored is not None
        body, content_type = stored
        assert b"Hello World" in body
        assert content_type and "text/html" in content_type

    async def test_quarantine_path_still_persists_raw_body(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        # The broken page fails every selector -> batch quarantined. The
        # raw body must still be retained — quarantines are exactly the
        # batches re-extraction exists for.
        (tmp_path / "raw-blog.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/page/broken"
        await worker.process(CrawlJob(site_slug="raw-blog", url=url))

        assert await _raw_count(sqlite_repo) == 1
        state = await sqlite_repo.get_state(url)
        assert state is not None
        stored = await sqlite_repo.get_raw_page(url, state.content_hash)
        assert stored is not None

    async def test_retain_raw_html_false_skips_storage(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "raw-blog.yaml").write_text(
            NO_RETAIN_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/page/hello"
        await worker.process(CrawlJob(site_slug="raw-blog", url=url))

        assert await _raw_count(sqlite_repo) == 0

    async def test_same_content_refetch_does_not_duplicate(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "raw-blog.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/page/hello"
        await worker.process(CrawlJob(site_slug="raw-blog", url=url))
        # Force a second full fetch of unchanged content by clearing the
        # conditional-request state, as the worker does on a fresh crawl.
        state = await sqlite_repo.get_state(url)
        assert state is not None
        state.etag = None
        state.last_modified = None
        await sqlite_repo.upsert_state(state)
        await worker.process(CrawlJob(site_slug="raw-blog", url=url))

        assert await _raw_count(sqlite_repo) == 1  # unique (url, hash) held
