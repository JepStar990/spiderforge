"""Scheduler GDELT refresh: due URLs re-attach cached GDELT metadata
instead of fetching the article page as HTML."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob, CrawlState
from spiderforge.pipeline import Scheduler
from spiderforge.pipeline.gdelt import GdeltDiscovery, GdeltResponse

ARTICLES_JSON = {
    "articles": [
        {
            "url": "https://news.example.com/articles/rug",
            "title": "Rug",
            "seendate": "20261214T174500Z",
            "domain": "news.example.com",
        }
    ]
}
RUG_URL = "https://news.example.com/articles/rug"
EXPECTED_META = {
    "title": "Rug",
    "seendate": "20261214T174500Z",
    "domain": "news.example.com",
    "link": RUG_URL,
}

SITE_YAML = """
slug: gdelt-eng
name: GDELT
base_url: https://www.gdeltproject.org
language: eng
gdelt:
  sourcelang: eng
  timespan: 1d
  max_records: 200
fields:
  - {name: title, type: str, strategies: [{kind: json, selector: title}]}
"""


class FakeStorage:
    def __init__(self, due: list[CrawlState]) -> None:
        self.due = due

    async def get_state(self, url: str) -> CrawlState | None:
        return None

    async def list_due(self, site_slug: str, now: datetime, limit: int) -> list[CrawlState]:
        return self.due


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[CrawlJob] = []

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None:
        del browser
        self.jobs.append(job)

    async def size(self) -> int:
        return len(self.jobs)


def make_due(url: str) -> CrawlState:
    return CrawlState(
        url=url,
        site_slug="gdelt-eng",
        next_due_at=datetime.now(UTC) - timedelta(minutes=5),
    )


def ok_fetch():
    async def fetch(url: str):
        return GdeltResponse(200, "application/json", json.dumps(ARTICLES_JSON).encode())

    return fetch


def make_scheduler(tmp_path: Path, *, due, queue, gdelt=None) -> Scheduler:
    (tmp_path / "gdelt-eng.yaml").write_text(SITE_YAML)
    registry = SiteRegistry(tmp_path)
    return Scheduler(registry, queue, FakeStorage(due), gdelt=gdelt)


async def test_schedule_due_attaches_cached_meta(tmp_path) -> None:
    queue = FakeQueue()
    gdelt = GdeltDiscovery(FakeStorage([]), queue, fetch=ok_fetch(), min_interval_s=0.0)
    scheduler = make_scheduler(tmp_path, due=[make_due(RUG_URL)], queue=queue, gdelt=gdelt)
    await gdelt.entries(scheduler._registry.get("gdelt-eng"))  # warm the cache

    scheduled = await scheduler.schedule_due()

    assert scheduled == 1
    assert queue.jobs[0].kind == "refresh"
    assert queue.jobs[0].document_meta == EXPECTED_META


async def test_schedule_due_cold_cache_requeries(tmp_path) -> None:
    """A restarted scheduler has an empty meta cache — the due URL still
    gets its metadata, at the cost of one GDELT query."""
    calls = 0

    async def fetch(url: str):
        nonlocal calls
        calls += 1
        return GdeltResponse(200, "application/json", json.dumps(ARTICLES_JSON).encode())

    queue = FakeQueue()
    gdelt = GdeltDiscovery(FakeStorage([]), queue, fetch=fetch, min_interval_s=0.0)
    scheduler = make_scheduler(tmp_path, due=[make_due(RUG_URL)], queue=queue, gdelt=gdelt)

    scheduled = await scheduler.schedule_due()

    assert scheduled == 1
    assert calls == 1
    assert queue.jobs[0].document_meta == EXPECTED_META


async def test_due_url_absent_from_window_is_skipped(tmp_path) -> None:
    """A URL that left the GDELT window must not refresh as HTML — json-
    only selectors would quarantine every record."""
    queue = FakeQueue()
    gdelt = GdeltDiscovery(FakeStorage([]), queue, fetch=ok_fetch(), min_interval_s=0.0)
    gone = "https://news.example.com/articles/gone"
    scheduler = make_scheduler(tmp_path, due=[make_due(gone)], queue=queue, gdelt=gdelt)

    scheduled = await scheduler.schedule_due()

    assert scheduled == 0
    assert queue.jobs == []


async def test_gdelt_without_ingester_skips(tmp_path) -> None:
    """A gdelt site with no ingester wired cannot refresh — skip rather
    than fall back to an HTML fetch."""
    queue = FakeQueue()
    scheduler = make_scheduler(tmp_path, due=[make_due(RUG_URL)], queue=queue, gdelt=None)

    scheduled = await scheduler.schedule_due()

    assert scheduled == 0
    assert queue.jobs == []


async def test_seed_sites_wires_gdelt(tmp_path) -> None:
    queue = FakeQueue()
    gdelt = GdeltDiscovery(FakeStorage([]), queue, fetch=ok_fetch(), min_interval_s=0.0)
    scheduler = make_scheduler(tmp_path, due=[], queue=queue, gdelt=gdelt)

    seeded = await scheduler.seed_sites()

    assert seeded == 1
    assert queue.jobs[0].kind == "discover"
    assert queue.jobs[0].document_meta == EXPECTED_META
