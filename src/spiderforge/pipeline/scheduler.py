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
from spiderforge.contracts.models import CrawlJob, SiteConfig
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.pipeline.api_discovery import ApiDiscovery
from spiderforge.pipeline.feeds import FeedIngestion
from spiderforge.pipeline.gdelt import GdeltDiscovery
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
        raw_retention_batch_size: int = 5000,
        api_discovery: ApiDiscovery | None = None,
        feeds: FeedIngestion | None = None,
        gdelt: GdeltDiscovery | None = None,
    ) -> None:
        self._registry = registry
        self._queue = queue
        self._storage = storage
        self._interval_s = interval_s
        self._limit = refresh_limit_per_site
        self._sitemaps = sitemaps
        self._raw_retention_days = raw_retention_days
        self._raw_retention_batch_size = raw_retention_batch_size
        self._api_discovery = api_discovery
        self._feeds = feeds
        self._gdelt = gdelt

    async def seed_sites(self) -> int:
        """Enqueue discover jobs for every configured URL not yet seen,
        expanding any declared sitemap_urls along the way."""
        seeded = 0
        for site in self._registry.all().values():
            for url in site.urls:
                state = await self._storage.get_state(url)
                if state is None:
                    await self._queue.put(
                        CrawlJob(
                            site_slug=site.slug, url=url, kind="discover",
                        ),
                        browser=site.requires_js,
                    )
                    seeded += 1
            if self._sitemaps is not None:
                seeded += await self._sitemaps.seed(site)
            if self._api_discovery is not None:
                seeded += await self._api_discovery.seed(site)
            if self._feeds is not None:
                seeded += await self._feeds.seed(site)
            if self._gdelt is not None:
                seeded += await self._gdelt.seed(site)
        return seeded

    async def schedule_due(self) -> int:
        """Enqueue refresh jobs for URLs whose crawl interval elapsed.

        Metadata-extract sites (feed_extract, gdelt) refresh against the
        current metadata document, not the article page: the cached
        entry is re-attached, and a due URL that has left the window is
        skipped (logged) rather than fetched as HTML — json-only
        selectors would quarantine it.
        """
        scheduled = 0
        now = datetime.now(UTC)
        for site in self._registry.all().values():
            due = await self._storage.list_due(site.slug, now, limit=self._limit)
            for state in due:
                if site.feed_extract or site.gdelt is not None:
                    meta = await self._document_meta_for(site, state.url)
                    if meta is None:
                        kind = "feed_entry_missing" if site.feed_extract else "gdelt_entry_missing"
                        log.info(kind, site=site.slug, url=state.url)
                        continue
                    await self._queue.put(
                        CrawlJob(
                            site_slug=site.slug,
                            url=state.url,
                            kind="refresh",
                            document_meta=meta,
                        ),
                        browser=site.requires_js,
                    )
                else:
                    await self._queue.put(
                        CrawlJob(
                            site_slug=site.slug, url=state.url, kind="refresh",
                        ),
                        browser=site.requires_js,
                    )
                scheduled += 1
        return scheduled

    async def _document_meta_for(
        self, site: SiteConfig, url: str
    ) -> dict[str, str] | None:
        """Cached metadata document for a due URL; None when the URL left
        the source window (or no ingester is wired — bare constructions
        in tests)."""
        if site.feed_extract:
            if self._feeds is None:
                log.warning("feed_extract_without_ingester", site=site.slug)
                return None
            return (await self._feeds.entries(site)).get(url)
        if self._gdelt is None:
            log.warning("gdelt_without_ingester", site=site.slug)
            return None
        return (await self._gdelt.entries(site)).get(url)

    async def tick(self) -> None:
        self._registry.reload()
        seeded = await self.seed_sites()
        scheduled = await self.schedule_due()
        if self._raw_retention_days > 0:
            # Server-side cleanup for operators who offload raw pages to
            # cloud storage and keep only a rolling window locally. The
            # repository deletes only pages arachne has COMMITTED, in
            # batches bounded by raw_retention_batch_size (ADR-0005).
            cutoff = datetime.now(UTC) - timedelta(days=self._raw_retention_days)
            deleted = await self._storage.delete_raw_older_than(
                cutoff, limit=self._raw_retention_batch_size
            )
            if deleted:
                log.info("raw_retention_cleanup", deleted=deleted, days=self._raw_retention_days)
        metrics.QUEUE_SIZE.set(await self._queue.size())
        oldest_age = await self._queue.oldest_job_age()
        if oldest_age is not None:
            metrics.QUEUE_OLDEST_AGE.set(oldest_age)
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
