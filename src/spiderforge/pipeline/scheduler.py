"""Crawl scheduler — decides WHAT gets crawled and WHEN.

Incremental crawling lives here:
- Seed: every configured URL without stored state becomes a discover job.
- Refresh: URLs whose next_due_at has passed become refresh jobs.
- The registry is reloaded each tick so config edits take effect live.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.pipeline.api_discovery import ApiDiscovery
from spiderforge.pipeline.sitemaps import SitemapIngestion
from spiderforge.ports import QueueBackend, StorageRepository

log = slog.get_logger("scheduler")


class Scheduler:
    def __init__(
        self,
        registry: SiteRegistry,
        queue: QueueBackend,
        storage: StorageRepository,
        *,
        interval_s: float = 30.0,
        refresh_limit_per_site: int = 200,
        sitemaps: SitemapIngestion | None = None,
        raw_retention_days: int = 0,
        api_discovery: ApiDiscovery | None = None,
    ) -> None:
        self._registry = registry
        self._queue = queue
        self._storage = storage
        self._interval_s = interval_s
        self._limit = refresh_limit_per_site
        self._sitemaps = sitemaps
        self._raw_retention_days = raw_retention_days
        self._api_discovery = api_discovery

    async def seed_sites(self) -> int:
        """Enqueue discover jobs for every configured URL not yet seen,
        expanding any declared sitemap_urls along the way."""
        seeded = 0
        for site in self._registry.all().values():
            for url in site.urls:
                state = await self._storage.get_state(url)
                if state is None:
                    await self._queue.put(
                        CrawlJob(site_slug=site.slug, url=url, kind="discover")
                    )
                    seeded += 1
            if self._sitemaps is not None:
                seeded += await self._sitemaps.seed(site)
            if self._api_discovery is not None:
                seeded += await self._api_discovery.seed(site)
        return seeded

    async def schedule_due(self) -> int:
        """Enqueue refresh jobs for URLs whose crawl interval elapsed."""
        scheduled = 0
        now = datetime.now(UTC)
        for site in self._registry.all().values():
            due = await self._storage.list_due(site.slug, now, limit=self._limit)
            for state in due:
                await self._queue.put(
                    CrawlJob(site_slug=site.slug, url=state.url, kind="refresh")
                )
                scheduled += 1
        return scheduled

    async def tick(self) -> None:
        self._registry.reload()
        seeded = await self.seed_sites()
        scheduled = await self.schedule_due()
        if self._raw_retention_days > 0:
            # Server-side cleanup for operators who offload raw pages to
            # cloud storage and keep only a rolling window locally.
            cutoff = datetime.now(UTC) - timedelta(days=self._raw_retention_days)
            deleted = await self._storage.delete_raw_older_than(cutoff)
            if deleted:
                log.info("raw_retention_cleanup", deleted=deleted, days=self._raw_retention_days)
        metrics.QUEUE_SIZE.set(await self._queue.size())
        if seeded or scheduled:
            log.info("scheduler.tick", seeded=seeded, scheduled=scheduled)

    async def run(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler.tick_failed")
            await asyncio.sleep(self._interval_s)


def make_seed_due_at(interval_s: float, now: datetime | None = None) -> datetime:
    """next_due_at for a URL freshly crawled with the site's interval."""
    base = now or datetime.now(UTC)
    return base + timedelta(seconds=interval_s)
