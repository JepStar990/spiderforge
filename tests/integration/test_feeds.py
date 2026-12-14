"""End-to-end feed ingestion: declared feed -> discover jobs -> crawled."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest_asyncio
from sqlalchemy import select

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.extraction import ExtractionEngine, SelectorHealthTracker
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker, Scheduler
from spiderforge.pipeline.feeds import FeedIngestion
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage import PostgresRepository, SQLiteRepository
from spiderforge.storage.db import build_engine, build_session_factory, ensure_schema
from spiderforge.storage.models import RecordRow
from spiderforge.validation import ContractValidator, QuarantineGate
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: feed-site
name: Feed Site
version: 1
schema_version: 1
base_url: {base}
allowed_domains: ["127.0.0.1"]
feed_urls:
  - {base}/feed.xml
crawl_interval_seconds: 3600
retain_raw_html: false
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Article'].headline | [0]"
      - kind: css
        selector: "h1"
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


class TestFeedIngestion:
    async def test_scheduler_expands_feed_and_seeds_jobs(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "feed-site.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()

        scheduler = Scheduler(
            registry,
            queue,
            repository,
            feeds=FeedIngestion(http_client, repository, queue),
        )
        seeded = await scheduler.seed_sites()
        # The off-site item and the tracking-param variant of /page/hello
        # are filtered; exactly the two clean articles survive.
        assert seeded == 2
        urls = [job.url for job in (await queue.get(), await queue.get()) if job]
        assert set(urls) == {
            f"{fixture_server.base_url}/page/hello",
            f"{fixture_server.base_url}/page/mutable",
        }

        # The discovered jobs crawl like any other job.
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            concurrency=1,
        )
        await worker.process(CrawlJob(site_slug="feed-site", url=urls[0]))
        state = await repository.get_state(urls[0])
        assert state is not None
        assert state.content_hash

    async def test_second_tick_does_not_reenqueue(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "feed-site.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        scheduler = Scheduler(
            registry,
            queue,
            repository,
            feeds=FeedIngestion(http_client, repository, queue),
        )
        assert await scheduler.seed_sites() == 2
        # Both URLs now have state after crawling them once (MemoryQueue
        # blocks on get() when empty, so process exactly the two jobs).
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            concurrency=1,
        )
        for _ in range(2):
            job = await queue.get()
            await worker.process(job)
        assert await scheduler.seed_sites() == 0

    async def test_discovered_article_is_extracted_and_stored(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        """A feed-discovered article flows through the full content stage
        and lands in records (the fixture article carries JSON-LD)."""
        (tmp_path / "feed-site.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        scheduler = Scheduler(
            registry,
            queue,
            sqlite_repo,
            feeds=FeedIngestion(http_client, sqlite_repo, queue),
        )
        assert await scheduler.seed_sites() == 2

        health = SelectorHealthTracker(sqlite_repo)
        engine = ExtractionEngine(health=health)
        stage = ExtractValidateStoreStage(
            sqlite_repo, engine, ContractValidator(sqlite_repo), QuarantineGate(sqlite_repo)
        )
        worker = CrawlWorker(
            queue,
            sqlite_repo,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            content_stage=stage,
            concurrency=1,
        )
        job = await queue.get()
        await worker.process(job)

        async with sqlite_repo._sessions() as session:  # test-introspection only
            rows = (await session.execute(select(RecordRow))).scalars().all()
        assert len(rows) == 1
        assert rows[0].site_slug == "feed-site"
        assert rows[0].url == job.url
        # No language declared -> no language key (existing hashes intact).
        assert "language" not in rows[0].payload


FEED_EXTRACT_YAML = """
slug: feed-extract-site
name: Feed Extract Site
version: 1
schema_version: 1
base_url: {base}
allowed_domains: ["127.0.0.1"]
feed_urls:
  - {base}/feed.xml
feed_extract: true
language: en
crawl_interval_seconds: 3600
retain_raw_html: false
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: json
        selector: title
  - name: summary
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: summary
  - name: author
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: author
  - name: published
    type: datetime
    required: true
    strategies:
      - kind: json
        selector: published
rate_limit:
  bucket: {rate: 100.0, burst: 50}
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
"""


def make_extract_worker(repository, registry, http_client, queue):
    health = SelectorHealthTracker(repository)
    engine = ExtractionEngine(health=health)
    stage = ExtractValidateStoreStage(
        repository, engine, ContractValidator(repository), QuarantineGate(repository)
    )
    return CrawlWorker(
        queue,
        repository,
        build_limiter(registry.all()),
        registry,
        StaticFetcher(http_client),
        RobotsCache(http_client),
        content_stage=stage,
        concurrency=1,
    )


class TestFeedExtract:
    async def test_feed_extract_job_stores_records_without_fetching_article(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        """Entry metadata is the whole document: records land with title/
        summary/author/published/language and the article page is never
        requested."""
        (tmp_path / "feed-extract-site.yaml").write_text(
            FEED_EXTRACT_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        scheduler = Scheduler(
            registry,
            queue,
            sqlite_repo,
            feeds=FeedIngestion(http_client, sqlite_repo, queue),
        )
        assert await scheduler.seed_sites() == 2

        hello = f"{fixture_server.base_url}/page/hello"
        discover = await queue.get()
        assert discover.document_meta is not None
        assert discover.document_meta["published"].startswith("Wed, 10 Dec 2026")

        worker = make_extract_worker(sqlite_repo, registry, http_client, queue)
        await worker.process(discover)

        async with sqlite_repo._sessions() as session:  # test-introspection only
            rows = (await session.execute(select(RecordRow))).scalars().all()
        assert len(rows) == 1
        payload = rows[0].payload
        assert payload["title"] == "Hello"
        assert payload["summary"] == "Summary for hello"
        assert payload["author"] == "Feed Author"
        assert payload["published"].startswith("2026-12-10")
        assert payload["language"] == "en"

        state = await sqlite_repo.get_state(discover.url)
        assert state is not None
        assert state.state.value == "active"
        assert state.content_hash

        # The article page itself was never requested — only the feed.
        assert "/page/hello" not in fixture_server.request_paths
        assert fixture_server.request_paths.count("/feed.xml") == 1
        assert "/page/mutable" not in fixture_server.request_paths
        assert hello in discover.url

    async def test_feed_extract_refresh_uses_cached_entry_and_hash_skips(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        """A due feed-extract URL refreshes against the cached entry; the
        unchanged entry hash-skips without re-extracting."""
        (tmp_path / "feed-extract-site.yaml").write_text(
            FEED_EXTRACT_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        scheduler = Scheduler(
            registry,
            queue,
            sqlite_repo,
            feeds=FeedIngestion(http_client, sqlite_repo, queue),
        )
        assert await scheduler.seed_sites() == 2

        worker = make_extract_worker(sqlite_repo, registry, http_client, queue)
        # Process both discover jobs (MemoryQueue blocks on get() when
        # empty, so drain exactly the two seeded jobs).
        discover = await queue.get()
        await worker.process(discover)
        second = await queue.get()
        await worker.process(second)

        # Make the crawled URL due again.
        state = await sqlite_repo.get_state(discover.url)
        assert state is not None
        state.next_due_at = datetime.now(UTC) - timedelta(minutes=5)
        await sqlite_repo.upsert_state(state)

        scheduled = await scheduler.schedule_due()
        assert scheduled == 1
        refresh = await queue.get()
        assert refresh.kind == "refresh"
        assert refresh.document_meta == discover.document_meta

        await worker.process(refresh)

        async with sqlite_repo._sessions() as session:  # test-introspection only
            count = (
                await session.execute(select(RecordRow).where(RecordRow.url == refresh.url))
            ).scalars().all()
        assert len(count) == 1  # hash-skipped: no re-extract, no re-store
        assert "/page/hello" not in fixture_server.request_paths

    async def test_feed_extract_cold_cache_refresh_reexpands(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        """A restarted scheduler has no entry cache — the due URL still
        refreshes feed-backed, at the cost of one feed re-fetch."""
        (tmp_path / "feed-extract-site.yaml").write_text(
            FEED_EXTRACT_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        scheduler = Scheduler(
            registry,
            queue,
            sqlite_repo,
            feeds=FeedIngestion(http_client, sqlite_repo, queue),
        )
        assert await scheduler.seed_sites() == 2
        worker = make_extract_worker(sqlite_repo, registry, http_client, queue)
        discover = await queue.get()
        await worker.process(discover)

        state = await sqlite_repo.get_state(discover.url)
        assert state is not None
        state.next_due_at = datetime.now(UTC) - timedelta(minutes=5)
        await sqlite_repo.upsert_state(state)

        # Fresh scheduler + ingester: the entry cache is cold.
        fresh_queue = MemoryQueue()
        fresh_scheduler = Scheduler(
            registry,
            fresh_queue,
            sqlite_repo,
            feeds=FeedIngestion(http_client, sqlite_repo, fresh_queue),
        )
        scheduled = await fresh_scheduler.schedule_due()
        assert scheduled == 1
        refresh = await fresh_queue.get()
        assert refresh.document_meta == discover.document_meta
        assert fixture_server.request_paths.count("/feed.xml") == 2

        await worker.process(refresh)
        assert "/page/hello" not in fixture_server.request_paths
