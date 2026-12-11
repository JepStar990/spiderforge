"""API-source end to end: page URL -> backend JSON -> records + raw retention.

The takealot pattern: the page is a bot-walled shell, the data lives
behind a JSON endpoint keyed by the product id. The worker derives the
API URL from the page URL, fetches it with device impersonation, and
extracts fields with json strategies. The raw JSON body is retained
like any other fetch (no data loss).
"""

from __future__ import annotations

from pathlib import Path

import pytest_asyncio
from sqlalchemy import func, select

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.extraction import ExtractionEngine, SelectorHealthTracker
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage import SQLiteRepository
from spiderforge.storage.db import build_engine, build_session_factory, ensure_schema
from spiderforge.storage.models import RawPageRow, RecordRow
from spiderforge.validation import ContractValidator, QuarantineGate
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: api-shop
name: API Shop
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/p/42
crawl_interval_seconds: 3600
api:
  product_url_template: "{base}/api/products/{id}"
  id_regex: "/p/([0-9]+)"
  headers:
    X-App-Client: spiderforge-test
fields:
  - name: name
    type: str
    required: true
    strategies:
      - kind: json
        selector: "product.name"
  - name: price_cents
    type: price_cents
    required: true
    strategies:
      - kind: json
        selector: "product.price.amount"
  - name: image
    type: url
    required: false
    default: ''
    strategies:
      - kind: json
        selector: "product.image"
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
    return worker


class TestApiSourceEndToEnd:
    async def test_page_url_fetches_api_and_stores_records(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "api-shop.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        page_url = f"{fixture_server.base_url}/p/42"
        await worker.process(CrawlJob(site_slug="api-shop", url=page_url))

        async with sqlite_repo._sessions() as session:  # test-introspection only
            records = (await session.execute(select(RecordRow))).scalars().all()
            raw_rows = (await session.execute(select(RawPageRow))).scalars().all()

        assert len(records) == 1
        assert records[0].payload["name"] == "API Product 42"
        assert records[0].payload["price_cents"] == 129900
        assert records[0].payload["image"] == "https://cdn.example.com/img.png"

        # The raw JSON body is retained, typed as JSON - re-extractable
        # (compressed at rest; the repository decompresses on read).
        assert len(raw_rows) == 1
        assert raw_rows[0].content_type.startswith("application/json")
        stored = await sqlite_repo.get_raw_page(page_url, raw_rows[0].content_hash)
        assert stored is not None
        body, _ = stored
        assert b'"name": "API Product 42"' in body

    async def test_page_url_without_id_marks_error(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "api-shop.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        # No id in the URL: the API cannot be asked, the URL errors out
        # instead of silently storing nothing.
        url = f"{fixture_server.base_url}/category/lamps"
        await worker.process(CrawlJob(site_slug="api-shop", url=url))

        state = await sqlite_repo.get_state(url)
        assert state is not None
        assert state.state.value == "error"
        async with sqlite_repo._sessions() as session:
            count = await session.scalar(select(func.count()).select_from(RecordRow))
        assert count == 0
