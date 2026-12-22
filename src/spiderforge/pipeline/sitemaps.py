"""Sitemap ingestion — expand declared sitemap_urls into crawl jobs.

Site configs may declare ``sitemap_urls`` instead of hand-listing every
product URL. The scheduler asks this stage to expand them: sitemap
indexes are followed one level deep (a URL list whose entries are
mostly .xml files is treated as an index), and the resulting URLs are
enqueued as discover jobs — deduped against ``crawl_state``, so the
expansion is re-fetched daily but a URL is only ever crawled once per
its schedule. URLs outside the site's effective domains are dropped:
a sitemap pointing at a sister property must not feed foreign pages
into this site's extractors.

The sitemap fetch itself is direct (not gated by robots.txt): the
robots gate still applies to every page fetch the worker performs.
Expansions are cached per site for 24h so the scheduler tick stays
cheap.
"""

from __future__ import annotations

import contextlib
import gzip
import re
import time
from urllib.parse import urlparse

import httpx

from spiderforge.contracts.models import CrawlJob, SiteConfig
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.ports import CrawlStateLookup, QueueBackend

log = slog.get_logger("pipeline")

_TTL_S = 86400.0  # one expansion per site per day
_INDEX_DEPTH = 1
_LOC_RE = re.compile(r"<loc>([^<]+)</loc>")
_SITEMAPISH_RE = re.compile(r"\.xml(\.gz)?$|sitemap", re.I)


def on_site(url: str, domains: list[str]) -> bool:
    """True when url's host is one of the site's domains or a subdomain.

    Sitemaps sometimes point at a sister property (e.g. istore.co.za's
    sitemap lists istorepreowned.co.za); crawling those under this site's
    config would extract garbage with the wrong selectors. Leading www.
    is ignored on both sides - it is a host convention, not a boundary.
    """
    host = (urlparse(url).hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    return any(
        host == domain or host.endswith("." + domain)
        for domain in (_strip_www(d) for d in domains if d)
    )


def _strip_www(host: str) -> str:
    host = host.lower()
    return host[4:] if host.startswith("www.") else host


def sitemap_text(content: bytes) -> str:
    """Sitemap body as text; .xml.gz files are gzip payloads, not
    content-encoded responses, so httpx leaves them compressed."""
    if content[:2] == b"\x1f\x8b":
        with contextlib.suppress(OSError):
            content = gzip.decompress(content)
    return content.decode("utf-8", "replace")


class SitemapIngestion:
    def __init__(
        self,
        client: httpx.AsyncClient,
        storage: CrawlStateLookup,
        queue: QueueBackend,
    ) -> None:
        self._client = client
        self._storage = storage
        self._queue = queue
        self._cache: dict[str, tuple[float, list[str]]] = {}

    async def seed(self, config: SiteConfig, limit: int = 200) -> int:
        """Expand the site's sitemaps and enqueue unseen URLs; returns the
        count enqueued. No sitemap declared = nothing to do."""
        if not config.sitemap_urls:
            return 0
        urls = await self._expand(config)
        enqueued = 0
        for url in urls:
            if enqueued >= limit:
                break
            if await self._storage.get_state(url) is not None:
                continue
            await self._queue.put(
                CrawlJob(
                    site_slug=config.slug, url=url, kind="discover",
                ),
                browser=config.requires_js,
            )
            enqueued += 1
        if enqueued:
            metrics.DISCOVERED_LINKS.labels(config.slug).inc(enqueued)
            log.info(
                "sitemap_seeded",
                site=config.slug,
                enqueued=enqueued,
                expanded=len(urls),
            )
        return enqueued

    async def _expand(self, config: SiteConfig) -> list[str]:
        cached = self._cache.get(config.slug)
        if cached is not None and time.monotonic() - cached[0] < _TTL_S:
            return cached[1]
        found: list[str] = []
        for sitemap_url in config.sitemap_urls:
            found.extend(await self._fetch(sitemap_url, depth=0))
        found = [u for u in found if on_site(u, config.effective_domains())]
        self._cache[config.slug] = (time.monotonic(), found)
        if not found:
            # A declared sitemap that yields nothing is a config/site
            # breakage signal, never a silent empty crawl.
            log.warning("sitemap_empty", site=config.slug, urls=config.sitemap_urls)
        return found

    async def _fetch(self, url: str, depth: int) -> list[str]:
        try:
            response = await self._client.get(url, timeout=30.0)
        except httpx.HTTPError as exc:
            log.warning("sitemap_fetch_failed", url=url, error=str(exc))
            return []
        if response.status_code != 200:
            log.warning("sitemap_fetch_failed", url=url, status=response.status_code)
            return []
        locs = [m.group(1) for m in _LOC_RE.finditer(sitemap_text(response.content))]
        if not locs:
            return []
        # Index detection: a list whose entries are mostly sitemap files
        # is an index — recurse once; anything else is a URL list.
        sitemapish = sum(1 for loc in locs if _SITEMAPISH_RE.search(loc))
        if depth < _INDEX_DEPTH and sitemapish > len(locs) / 2:
            expanded: list[str] = []
            for sub in locs[:50]:
                expanded.extend(await self._fetch(sub, depth=depth + 1))
            return expanded
        return locs
