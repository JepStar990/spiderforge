"""Scheduler feed-extract refresh: due URLs re-attach the cached feed
entry instead of fetching the article page as HTML."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import respx

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob, CrawlState
from spiderforge.pipeline import Scheduler
from spiderforge.pipeline.feeds import FeedIngestion

FEED_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>News</title>
<item><title>Rug</title>
<link>https://news.example.com/articles/rug</link>
<pubDate>Wed, 10 Dec 2026 10:00:00 +0200</pubDate>
<description>Summary for rug</description></item>
</channel></rss>"""

RUG_URL = "https://news.example.com/articles/rug"
EXPECTED_ENTRY = {
    "title": "Rug",
    "link": RUG_URL,
    "summary": "Summary for rug",
    "published": "Wed, 10 Dec 2026 10:00:00 +0200",
}

SITE_YAML = """
slug: news
name: News
base_url: https://news.example.com
feed_urls:
  - https://news.example.com/feed.xml
feed_extract: {feed_extract}
fields:
  - {{name: title, type: str, strategies: [{{kind: json, selector: title}}]}}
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
        site_slug="news",
        next_due_at=datetime.now(UTC) - timedelta(minutes=5),
    )


def make_scheduler(tmp_path: Path, *, due, queue, feeds=None) -> Scheduler:
    registry = SiteRegistry(_write(tmp_path, SITE_YAML.format(feed_extract="true")))
    storage = FakeStorage(due)
    return Scheduler(registry, queue, storage, feeds=feeds)


def _write(tmp_path: Path, content: str) -> Path:
    path = tmp_path / "news.yaml"
    path.write_text(content)
    return tmp_path


async def test_schedule_due_attaches_cached_entry(tmp_path) -> None:
    with respx.mock as router:
        router.get("https://news.example.com/feed.xml").mock(
            return_value=httpx.Response(200, text=FEED_XML)
        )
        async with httpx.AsyncClient() as client:
            queue = FakeQueue()
            feeds = FeedIngestion(client, FakeStorage([]), queue)
            scheduler = make_scheduler(tmp_path, due=[make_due(RUG_URL)], queue=queue, feeds=feeds)
            await feeds.seed(scheduler._registry.get("news"))  # warm the cache
            queue.jobs.clear()

            scheduled = await scheduler.schedule_due()

    assert scheduled == 1
    assert queue.jobs[0].kind == "refresh"
    assert queue.jobs[0].document_meta == EXPECTED_ENTRY


async def test_schedule_due_reexpands_on_cold_cache(tmp_path) -> None:
    """A restarted worker has an empty entry cache — the due URL still
    gets its entry, at the cost of one feed re-fetch."""
    requests = 0

    def handler(request):
        nonlocal requests
        requests += 1
        return httpx.Response(200, text=FEED_XML)

    with respx.mock as router:
        router.get("https://news.example.com/feed.xml").mock(side_effect=handler)
        async with httpx.AsyncClient() as client:
            queue = FakeQueue()
            feeds = FeedIngestion(client, FakeStorage([]), queue)
            scheduler = make_scheduler(tmp_path, due=[make_due(RUG_URL)], queue=queue, feeds=feeds)

            scheduled = await scheduler.schedule_due()

    assert scheduled == 1
    assert requests == 1
    assert queue.jobs[0].document_meta == EXPECTED_ENTRY


async def test_due_url_absent_from_feed_is_skipped(tmp_path) -> None:
    """A URL that left the feed must not refresh as HTML — json-only
    selectors would quarantine every record."""
    with respx.mock as router:
        router.get("https://news.example.com/feed.xml").mock(
            return_value=httpx.Response(200, text=FEED_XML)
        )
        async with httpx.AsyncClient() as client:
            queue = FakeQueue()
            feeds = FeedIngestion(client, FakeStorage([]), queue)
            gone = "https://news.example.com/articles/gone"
            scheduler = make_scheduler(tmp_path, due=[make_due(gone)], queue=queue, feeds=feeds)

            scheduled = await scheduler.schedule_due()

    assert scheduled == 0
    assert queue.jobs == []


async def test_non_feed_site_refresh_jobs_carry_no_entry(tmp_path) -> None:
    """Discovery-only feed sites refresh with plain jobs."""
    registry = SiteRegistry(_write(tmp_path, SITE_YAML.format(feed_extract="false")))
    queue = FakeQueue()
    scheduler = Scheduler(registry, queue, FakeStorage([make_due(RUG_URL)]), feeds=None)

    scheduled = await scheduler.schedule_due()

    assert scheduled == 1
    assert queue.jobs[0].document_meta is None


async def test_feed_extract_without_ingester_skips(tmp_path) -> None:
    """A feed_extract site with no ingester wired cannot refresh — skip
    loudly rather than fall back to an HTML fetch."""
    queue = FakeQueue()
    scheduler = make_scheduler(tmp_path, due=[make_due(RUG_URL)], queue=queue, feeds=None)

    scheduled = await scheduler.schedule_due()

    assert scheduled == 0
    assert queue.jobs == []
