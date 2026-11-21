"""Link discovery — the optional frontier for sites without sitemaps.

When a site config declares ``discovery:``, every crawled page is scanned
for links; matching, never-seen URLs are enqueued as discover jobs. The
site's rate limit applies when those jobs are fetched, so discovery never
changes how politely a site is crawled — only how much of it is found.

No link is enqueued twice from one page, and no link already known to
``crawl_state`` is re-enqueued.
"""

from __future__ import annotations

from fnmatch import fnmatch
from typing import Protocol
from urllib.parse import urldefrag, urljoin, urlparse

from parsel import Selector

from spiderforge.contracts.models import (
    CrawlJob,
    CrawlState,
    DiscoveryConfig,
    FetchResult,
    SiteConfig,
)
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.ports import QueueBackend

log = slog.get_logger("pipeline")

_SCHEMES = {"http", "https"}


class _CrawlStateLookup(Protocol):
    """The storage surface discovery needs (keeps the flow testable)."""

    async def get_state(self, url: str) -> CrawlState | None: ...


class LinkDiscovery:
    def __init__(self, storage: _CrawlStateLookup, queue: QueueBackend) -> None:
        self._storage = storage
        self._queue = queue

    async def discover(self, result: FetchResult, config: SiteConfig) -> int:
        """Scan the fetched page for followable links; returns the count enqueued."""
        discovery = config.discovery
        if discovery is None or result.body is None:
            return 0
        page = Selector(result.body.decode(errors="replace"))
        seen: set[str] = set()
        enqueued = 0
        for link in page.css(discovery.link_selector):
            if enqueued >= discovery.max_new_urls_per_page:
                break
            href = (link.attrib.get("href") or "").strip()
            if not href:
                continue
            absolute, _ = urldefrag(urljoin(result.url, href))
            if absolute in seen:
                continue
            seen.add(absolute)
            if not self._followable(absolute, config, discovery):
                continue
            if await self._storage.get_state(absolute) is not None:
                continue
            await self._queue.put(
                CrawlJob(site_slug=config.slug, url=absolute, kind="discover")
            )
            enqueued += 1
        if enqueued:
            metrics.DISCOVERED_LINKS.labels(config.slug).inc(enqueued)
            log.info(
                "links_discovered",
                site=config.slug,
                page=result.url,
                enqueued=enqueued,
            )
        return enqueued

    @staticmethod
    def _followable(url: str, config: SiteConfig, discovery: DiscoveryConfig) -> bool:
        """Same-site http(s) URL matching allow and no deny glob."""
        parsed = urlparse(url)
        if parsed.scheme not in _SCHEMES:
            return False
        host = parsed.hostname or ""
        if host not in config.effective_domains():
            return False
        if not any(fnmatch(url, pattern) for pattern in discovery.allow):
            return False
        return not any(fnmatch(url, pattern) for pattern in discovery.deny)
