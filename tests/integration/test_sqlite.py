"""The SQLite backend: full fetch -> extract -> validate -> store, no server.

Same contracts as the Postgres suite — the repository Protocol seam is
the point: everything above storage must not care which backend is
underneath.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest_asyncio
from sqlalchemy import func, select

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import (
    CrawlJob,
    CrawlState,
    CrawlStateEnum,
    ScrapedRecord,
    ValidationAction,
    ValidationReport,
)
from spiderforge.extraction import ExtractionEngine, SelectorHealthTracker
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage import SQLiteRepository
from spiderforge.storage.db import (
    build_engine,
    build_session_factory,
    ensure_schema,
)
from spiderforge.storage.models import QuarantineRow, RecordRow, SelectorHealthRow
from spiderforge.validation import ContractValidator, QuarantineGate
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: sqlite-blog
name: SQLite Blog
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


@pytest_asyncio.fixture
async def sqlite_repo(tmp_path: Path) -> SQLiteRepository:
    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path / 'spiderforge.db'}")
    ensure_schema(engine)
    repo = SQLiteRepository(build_session_factory(engine))
    yield repo
    await engine.dispose()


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
    return worker, queue


class TestSQLiteEndToEnd:
    async def test_full_pipeline_stores_records(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "sqlite-blog.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker, _ = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/page/hello"
        await worker.process(CrawlJob(site_slug="sqlite-blog", url=url))

        state = await sqlite_repo.get_state(url)
        assert state is not None
        assert state.state == CrawlStateEnum.ACTIVE
        assert state.content_hash

        async with sqlite_repo._sessions() as session:  # test-introspection only
            records = (await session.execute(select(RecordRow))).scalars().all()
            assert len(records) == 1
            assert records[0].payload["title"] == "Hello World"

    async def test_duplicate_hash_is_not_reinserted(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "sqlite-blog.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker, _ = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/page/hello"
        await worker.process(CrawlJob(site_slug="sqlite-blog", url=url))
        # Force a second content-stage run by clearing the validators.
        state = await sqlite_repo.get_state(url)
        assert state is not None
        state.etag = None
        state.last_modified = None
        await sqlite_repo.upsert_state(state)
        await worker.process(CrawlJob(site_slug="sqlite-blog", url=url))

        async with sqlite_repo._sessions() as session:
            count = await session.scalar(select(func.count()).select_from(RecordRow))
        assert count == 1  # unique record_hash index held

    async def test_quarantine_path(
        self, sqlite_repo: SQLiteRepository, fixture_server: FixtureServer, http_client, tmp_path
    ) -> None:
        (tmp_path / "sqlite-blog.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker, _ = make_worker(sqlite_repo, registry, http_client)

        # The broken page fails every selector -> batch quarantined.
        url = f"{fixture_server.base_url}/page/broken"
        await worker.process(CrawlJob(site_slug="sqlite-blog", url=url))

        async with sqlite_repo._sessions() as session:
            rows = (await session.execute(select(QuarantineRow))).scalars().all()
            health = (
                await session.execute(select(SelectorHealthRow))
            ).scalars().all()
        assert len(rows) >= 1
        assert len(health) >= 1  # selector health recorded on the failures

    async def test_quarantine_upserts_per_site_url(
        self,
        sqlite_repo: SQLiteRepository,
        fixture_server: FixtureServer,
        http_client,
        tmp_path,
    ) -> None:
        (tmp_path / "sqlite-blog.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker, _ = make_worker(sqlite_repo, registry, http_client)

        # Refresh cycles re-validate the same perpetually-invalid URL;
        # each cycle's quarantine must refresh the row, not append.
        url = f"{fixture_server.base_url}/page/broken"
        await worker.process(CrawlJob(site_slug="sqlite-blog", url=url))
        await worker.process(CrawlJob(site_slug="sqlite-blog", url=url))

        async with sqlite_repo._sessions() as session:
            rows = (await session.execute(select(QuarantineRow))).scalars().all()
        assert len(rows) == 1
        assert rows[0].url == url

    async def test_quarantine_intra_batch_duplicates_collapse(
        self, sqlite_repo: SQLiteRepository
    ) -> None:
        # Feed-style sources yield several records that share one URL (a
        # wiki onthisday day-feed: one endpoint, many page_title records).
        # The batch must collapse to one row per (site_slug, url) — Postgres
        # rejects the upsert outright when one batch carries the same key
        # twice ("ON CONFLICT DO UPDATE command cannot affect row a second
        # time"), SQLite silently applies them in sequence.
        url = "https://example.test/feed/onthisday/01/01"
        fetched_at = datetime.now(UTC)
        first = ScrapedRecord(
            site_slug="sqlite-blog",
            url=url,
            fetched_at=fetched_at,
            payload={"page_title": "Alpha"},
            field_sources={},
            record_hash="h1",
        )
        second = ScrapedRecord(
            site_slug="sqlite-blog",
            url=url,
            fetched_at=fetched_at,
            payload={"page_title": "Beta"},
            field_sources={},
            record_hash="h2",
        )
        report = ValidationReport(ok=False, action=ValidationAction.QUARANTINE)
        await sqlite_repo.quarantine([first, second], report)

        async with sqlite_repo._sessions() as session:
            rows = (await session.execute(select(QuarantineRow))).scalars().all()
        assert len(rows) == 1
        assert rows[0].payload == {"page_title": "Alpha"}  # first wins

    async def test_reset_crawl_semantics(self, sqlite_repo: SQLiteRepository) -> None:
        await sqlite_repo.upsert_state(CrawlState(url="http://x/a", site_slug="s1"))
        await sqlite_repo.upsert_state(CrawlState(url="http://x/b", site_slug="s1"))
        await sqlite_repo.upsert_state(CrawlState(url="http://x/c", site_slug="s2"))

        assert await sqlite_repo.count_crawl_state("s1") == 2
        assert await sqlite_repo.clear_crawl_state("s1") == 2
        assert await sqlite_repo.count_crawl_state("s1") == 0
        assert await sqlite_repo.count_crawl_state("s2") == 1  # other site intact
