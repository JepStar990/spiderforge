"""End-to-end GDELT discovery: query -> metadata-backed jobs -> records,
with the article page never requested."""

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
from spiderforge.pipeline.gdelt import GdeltDiscovery
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage import SQLiteRepository
from spiderforge.storage.db import build_engine, build_session_factory, ensure_schema
from spiderforge.storage.models import RecordRow
from spiderforge.validation import ContractValidator, QuarantineGate
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: gdelt-eng
name: GDELT Live News (English)
version: 1
schema_version: 1
base_url: {base}
language: eng
gdelt:
  sourcelang: eng
  timespan: 1d
  max_records: 200
crawl_interval_seconds: 3600
retain_raw_html: false
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: json
        selector: title
  - name: published
    type: datetime
    required: true
    strategies:
      - kind: json
        selector: seendate
  - name: domain
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: domain
  - name: sourcecountry
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: sourcecountry
  - name: socialimage
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: socialimage
"""


@pytest_asyncio.fixture
async def sqlite_repo(tmp_path: Path) -> SQLiteRepository:
    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path / 'spiderforge.db'}")
    ensure_schema(engine)
    repo = SQLiteRepository(build_session_factory(engine))
    yield repo
    await engine.dispose()


def make_worker(repository, registry, http_client, queue):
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


class TestGdeltDiscovery:
    async def test_gdelt_metadata_stored_without_fetching_article(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        """Metadata is the whole document: records land with title/date/
        domain/sourcecountry/socialimage/language and the article page is
        never requested."""
        (tmp_path / "gdelt-eng.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        gdelt = GdeltDiscovery(
            sqlite_repo,
            queue,
            client=http_client,
            endpoint=f"{fixture_server.base_url}/api/gdelt",
            min_interval_s=0.0,
        )
        scheduler = Scheduler(registry, queue, sqlite_repo, gdelt=gdelt)
        assert await scheduler.seed_sites() == 1

        discover = await queue.get()
        assert discover.document_meta is not None
        assert discover.document_meta["title"] == "Hello"

        worker = make_worker(sqlite_repo, registry, http_client, queue)
        await worker.process(discover)

        async with sqlite_repo._sessions() as session:  # test-introspection only
            rows = (await session.execute(select(RecordRow))).scalars().all()
        assert len(rows) == 1
        payload = rows[0].payload
        assert payload["title"] == "Hello"
        assert payload["published"].startswith("2026-12-14")
        assert payload["domain"] == "news.example.com"
        assert payload["sourcecountry"] == "United Kingdom"
        assert payload["socialimage"] == "https://news.example.com/img.jpg"
        assert payload["language"] == "eng"

        state = await sqlite_repo.get_state(discover.url)
        assert state is not None
        assert state.state.value == "active"
        assert state.content_hash

        # The article page itself was never requested — only the API.
        # (Not an exact-equality check: a prior test's slow response can
        # land in this window after the per-test reset clears the list.)
        assert fixture_server.request_paths.count("/api/gdelt") == 1
        assert "https://news.example.com/articles/hello" not in fixture_server.request_paths

    async def test_refresh_reattaches_meta_and_hash_skips(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        """A due GDELT URL refreshes against the cached metadata; the
        unchanged document hash-skips without re-extracting."""
        (tmp_path / "gdelt-eng.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        gdelt = GdeltDiscovery(
            sqlite_repo,
            queue,
            client=http_client,
            endpoint=f"{fixture_server.base_url}/api/gdelt",
            min_interval_s=0.0,
        )
        scheduler = Scheduler(registry, queue, sqlite_repo, gdelt=gdelt)
        assert await scheduler.seed_sites() == 1

        worker = make_worker(sqlite_repo, registry, http_client, queue)
        discover = await queue.get()
        await worker.process(discover)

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
        assert "https://news.example.com/articles/hello" not in fixture_server.request_paths
