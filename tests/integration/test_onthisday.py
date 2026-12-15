"""Wikipedia on-this-day shaped sites end to end: JSON API URLs -> records.

The history sites declare the REST endpoints directly in ``urls:`` and
extract with ``items.kind: json`` — JSON is detected by body content, so
no core machinery is involved. This locks the shape in place: int years
(including BC negatives), defaulted optional fields, and the graceful
empty-event day.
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
from spiderforge.storage.models import QuarantineRow, RecordRow
from spiderforge.validation import ContractValidator, QuarantineGate
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: wiki-ontd
name: Wikipedia On this day
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/api/ontd/1/1
  - {base}/api/ontd/partial
  - {base}/api/ontd/empty
crawl_interval_seconds: 3600
retain_raw_html: false
validation:
  partial_batches: true
items:
  kind: json
  selector: events
fields:
  - name: year
    type: int
    required: true
    strategies:
      - kind: json
        selector: year
  - name: text
    type: str
    required: true
    is_business_key: true
    strategies:
      - kind: json
        selector: text
  - name: page_title
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: "pages[0].title"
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
    stage = ExtractValidateStoreStage(
        repository, engine, ContractValidator(repository), QuarantineGate(repository)
    )
    queue = MemoryQueue()
    robots = RobotsCache(http_client)
    return CrawlWorker(
        queue,
        repository,
        limiter,
        registry,
        fetcher,
        robots,
        content_stage=stage,
        concurrency=1,
    )


class TestOnThisDay:
    async def test_events_json_is_extracted_and_stored(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "wiki-ontd.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/api/ontd/1/1"
        await worker.process(CrawlJob(site_slug="wiki-ontd", url=url))

        async with sqlite_repo._sessions() as session:  # test-introspection only
            records = (await session.execute(select(RecordRow))).scalars().all()

        assert len(records) == 2
        by_text = {r.payload["text"]: r.payload for r in records}
        assert by_text["Event one happened"]["year"] == 1901
        assert by_text["Event one happened"]["page_title"] == "Page One"
        # BC years are negative; an event with no pages defaults page_title.
        assert by_text["Event two happened"]["year"] == -44
        assert by_text["Event two happened"]["page_title"] == ""

    async def test_partial_batches_store_complete_and_quarantine_incomplete(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        """A day with one year-less event: the two complete events are
        stored, the incomplete one is quarantined — not the whole batch."""
        (tmp_path / "wiki-ontd.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/api/ontd/partial"
        await worker.process(CrawlJob(site_slug="wiki-ontd", url=url))

        async with sqlite_repo._sessions() as session:  # test-introspection only
            records = (await session.execute(select(RecordRow))).scalars().all()
            quarantined = (
                await session.execute(select(QuarantineRow))
            ).scalars().all()

        assert {r.payload["text"] for r in records} == {
            "Event one happened",
            "Event two happened",
        }
        assert len(quarantined) == 1
        assert quarantined[0].payload["text"] == "Event three has no year"
        state = await sqlite_repo.get_state(url)
        assert state is not None
        assert state.state.value == "active"

    async def test_empty_events_day_stores_nothing_and_stays_active(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "wiki-ontd.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        url = f"{fixture_server.base_url}/api/ontd/empty"
        await worker.process(CrawlJob(site_slug="wiki-ontd", url=url))

        async with sqlite_repo._sessions() as session:  # test-introspection only
            count = await session.scalar(select(func.count()).select_from(RecordRow))
        assert count == 0
        state = await sqlite_repo.get_state(url)
        assert state is not None
        assert state.state.value == "active"
