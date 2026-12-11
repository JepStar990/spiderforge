"""Raw-page retention: every fetched body is persisted for re-extraction.

One row per content version: identical bytes are never stored twice,
changed content appends a new version. Bodies are gzip at rest and
get_raw_page returns the exact original bytes. Retention cleanup keys on
fetched_at — the age of the captured version.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest_asyncio
from sqlalchemy import func, select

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

        cutoff = datetime.now(UTC) - timedelta(days=3)
        deleted = await sqlite_repo.delete_raw_older_than(cutoff)
        assert deleted == 1
        assert await sqlite_repo.get_raw_page("https://x.test/old", "h-old") is None
        assert await sqlite_repo.get_raw_page("https://x.test/new", "h-new") == (b"new", None)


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
