"""Feed ingestion — expand declared feed_urls (RSS/Atom) into crawl jobs.

Site configs may declare ``feed_urls`` instead of hand-listing article
URLs. The scheduler asks this stage to expand them: each feed is parsed
and its entry links are enqueued as discover jobs — deduped against
``crawl_state``, so the expansion is re-fetched daily but an article is
only ever crawled once per its schedule. Links outside the site's
effective domains are dropped, and tracking query params (utm_*, ocid,
xtor, ...) plus fragments are stripped so the same article arriving
with different tracking noise is not crawled twice.

Feed-extract mode (``feed_extract: true``): the entry's string metadata
(title/summary/published/author/link/id/updated) rides on the crawl job
as ``CrawlJob.document_meta`` and is the whole extraction document — the
worker never fetches the article page. The scheduler also re-attaches
the cached entry to refresh jobs so re-crawls stay feed-backed.

The feed fetch itself is direct (not gated by robots.txt): the robots
gate still applies to every article fetch the worker performs.
Expansions are cached per site for 24h so the scheduler tick stays
cheap.
"""

from __future__ import annotations

import re
import time
from urllib.parse import parse_qsl, urldefrag, urlencode, urlparse

import feedparser  # type: ignore[import-untyped]
import httpx

from spiderforge.contracts.models import CrawlJob, SiteConfig
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.pipeline.sitemaps import on_site
from spiderforge.ports import CrawlStateLookup, QueueBackend

log = slog.get_logger("pipeline")

_TTL_S = 86400.0  # one expansion per site per day
_MAX_ENQUEUED = 200
_TRACKING_PARAM_RE = re.compile(r"^(utm_|fbclid|ocid|xtor|at_|cmpid|mc_)", re.I)
# feedparser's plain string fields — the *_parsed struct_times and
# *_detail dicts are never included (CrawlJob.document_meta must be
# JSON-safe strings only).
_ENTRY_FIELDS = ("title", "link", "summary", "author", "published", "id", "updated")


def clean_feed_link(url: str) -> str | None:
    """Normalize one feed entry link; None when it is not crawlable.

    Non-http(s) schemes (mailto, tel) are dropped; the fragment is
    stripped; query params with tracking prefixes are removed (keeping
    the rest — a link that keys content in a query string is rare, but
    one that adds a session id is common).
    """
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"}:
        return None
    kept = [(k, v) for k, v in parse_qsl(parsed.query) if not _TRACKING_PARAM_RE.match(k)]
    base, _ = urldefrag(parsed._replace(query=urlencode(kept)).geturl())
    return base


def feed_links(content: bytes) -> list[str]:
    """Entry links of an RSS/Atom/RDF feed document.

    feedparser tolerates bozo-grade malformed feeds that still carry
    usable entries; entries without a link are skipped.
    """
    parsed = feedparser.parse(content)
    return [entry.link for entry in parsed.entries if entry.get("link")]


def feed_entries(content: bytes) -> dict[str, dict[str, str]]:
    """Cleaned link -> entry metadata dict for every crawlable entry.

    Only feedparser's plain string fields are kept (never *_parsed
    struct_times or *_detail dicts) so the dict is JSON-safe for
    CrawlJob.document_meta — and strict: missing, empty, and non-str
    values are dropped, never stored as None. The link is overwritten
    with the cleaned URL so a ``json`` selector on ``link`` yields the
    canonical URL. First entry wins on a cleaned-link collision
    (matches the dedupe order of feed_links/seed).
    """
    parsed = feedparser.parse(content)
    entries: dict[str, dict[str, str]] = {}
    for entry in parsed.entries:
        link = entry.get("link")
        if not link:
            continue
        cleaned = clean_feed_link(link)
        if cleaned is None:
            continue
        meta: dict[str, str] = {}
        for field in _ENTRY_FIELDS:
            # Membership check first: feedparser's dict __getitem__ has a
            # deprecation fallback for "updated" on RSS items that emits a
            # warning (an error under pytest) when the key is absent.
            if field not in entry:
                continue
            value = entry.get(field)
            if isinstance(value, str) and value:
                meta[field] = value
        meta["link"] = cleaned
        entries.setdefault(cleaned, meta)
    return entries


class FeedIngestion:
    def __init__(
        self,
        client: httpx.AsyncClient,
        storage: CrawlStateLookup,
        queue: QueueBackend,
    ) -> None:
        self._client = client
        self._storage = storage
        self._queue = queue
        self._cache: dict[str, tuple[float, dict[str, dict[str, str]]]] = {}

    async def seed(self, config: SiteConfig, limit: int = _MAX_ENQUEUED) -> int:
        """Expand the site's feeds and enqueue unseen article links; returns
        the count enqueued. No feed declared = nothing to do. In
        feed-extract mode each job carries its entry metadata."""
        if not config.feed_urls:
            return 0
        entries = await self.entries(config)
        enqueued = 0
        for url, entry in entries.items():
            if enqueued >= limit:
                break
            if await self._storage.get_state(url) is not None:
                continue
            await self._queue.put(
                CrawlJob(
                    site_slug=config.slug,
                    url=url,
                    kind="discover",
                    document_meta=entry if config.feed_extract else None,
                ),
                browser=config.requires_js,
            )
            enqueued += 1
        if enqueued:
            metrics.DISCOVERED_LINKS.labels(config.slug).inc(enqueued)
            log.info(
                "feed_seeded",
                site=config.slug,
                enqueued=enqueued,
                expanded=len(entries),
            )
        return enqueued

    async def entries(self, config: SiteConfig) -> dict[str, dict[str, str]]:
        """Cached cleaned-link -> entry dict expansion of the site's feeds
        ({} when no feed_urls). The scheduler uses this to seed discover
        jobs and to re-attach entries to feed-extract refresh jobs."""
        if not config.feed_urls:
            return {}
        cached = self._cache.get(config.slug)
        if cached is not None and time.monotonic() - cached[0] < _TTL_S:
            return cached[1]
        found: dict[str, dict[str, str]] = {}
        for feed_url in config.feed_urls:
            for url, entry in (await self._fetch_entries(feed_url)).items():
                if url not in found and on_site(url, config.effective_domains()):
                    found[url] = entry
        self._cache[config.slug] = (time.monotonic(), found)
        if not found:
            # A declared feed that yields nothing is a config/site
            # breakage signal, never a silent empty crawl.
            log.warning("feed_empty", site=config.slug, urls=config.feed_urls)
        return found

    async def _fetch_entries(self, url: str) -> dict[str, dict[str, str]]:
        try:
            response = await self._client.get(url, timeout=30.0)
        except httpx.HTTPError as exc:
            log.warning("feed_fetch_failed", url=url, error=str(exc))
            return {}
        if response.status_code != 200:
            log.warning("feed_fetch_failed", url=url, status=response.status_code)
            return {}
        return feed_entries(response.content)
