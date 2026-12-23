"""GDELT 2.0 DOC API discovery — per-language live-news article harvesting.

News in 64 languages with zero per-outlet configs: each GDELT site config
declares a ``gdelt:`` block, the scheduler queries the DOC API daily
(capped, cached, politely spaced), and each article's metadata (title,
seendate, domain, sourcecountry, socialimage) rides the crawl job as
``CrawlJob.document_meta`` — records are always metadata-extracted, never
fetched (the feed-extract mechanics, generalized). Article URLs are
cross-domain by design, so no on_site filtering applies.

GDELT etiquette: one request per 5s per IP (enforced on both initial
queries and retries), 429s are routine on shared IPs (plain-text body,
no Retry-After), and errors sometimes arrive as HTTP 200 plain text —
the content type gates parsing. A failed daily query caches its failure
for ~15 minutes so the 30s scheduler tick neither hammers the API nor
waits a full day to recover. Empty results are normal for small
languages (info log, not a warning).
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from urllib.parse import urlencode

import httpx

from spiderforge.contracts.models import CrawlJob, GdeltConfig, SiteConfig
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.pipeline.feeds import clean_feed_link
from spiderforge.ports import CrawlStateLookup, QueueBackend

log = slog.get_logger("pipeline")

_TTL_S = 86400.0  # one query per site per day
_FAIL_RETRY_S = 900.0  # retry a failed query after 15 minutes, not 24h
_MAX_ENQUEUED = 200  # daily intake, same as feeds/sitemaps
_MIN_INTERVAL_S = 5.0  # GDELT politeness: 1 request / 5s per IP
_MAX_RETRIES = 3  # attempts after the initial one
_BACKOFF_BASE_S = 5.0
_BACKOFF_MAX_S = 60.0

_ENDPOINT = "https://api.gdeltproject.org/api/v2/doc/doc"
_UA = (
    "SpiderforgeBot/0.1 (+https://github.com/JepStar990/spiderforge; "
    "GDELT news discovery)"
)
_META_FIELDS = ("title", "seendate", "domain", "socialimage", "sourcecountry")


@dataclass(frozen=True)
class GdeltResponse:
    """One query response: status plus content type — a 200 with a plain-
    text body is an error page, not an article list."""

    status: int
    content_type: str  # lowercased
    body: bytes


FetchFn = Callable[[str], Awaitable[GdeltResponse]]


def build_query_url(endpoint: str, gdelt: GdeltConfig) -> str:
    """The DOC API query URL for one config's language window."""
    params = {
        "query": f"sourcelang:{gdelt.sourcelang}",
        "mode": "artlist",
        "format": "json",
        "timespan": gdelt.timespan,
        "maxrecords": str(gdelt.max_records),
        "sort": "DateDesc",
    }
    return f"{endpoint}?{urlencode(params)}"


def parse_articles(body: bytes) -> dict[str, dict[str, str]]:
    """Cleaned article URL -> metadata dict for every crawlable article.

    Only non-empty string values of the meta fields survive (never None
    — CrawlJob.document_meta is strict); the link is overwritten with
    the cleaned URL; first article wins on a cleaned-link collision.
    Empty results ({}, missing articles key, garbage) all parse to {}.
    """
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return {}
    if not isinstance(payload, dict):
        return {}
    articles = payload.get("articles")
    if not isinstance(articles, list):
        return {}
    found: dict[str, dict[str, str]] = {}
    for article in articles:
        if not isinstance(article, dict):
            continue
        raw_url = article.get("url")
        if not isinstance(raw_url, str):
            continue
        cleaned = clean_feed_link(raw_url)
        if cleaned is None:
            continue
        meta: dict[str, str] = {}
        for field in _META_FIELDS:
            value = article.get(field)
            if isinstance(value, str) and value:
                meta[field] = value
        meta["link"] = cleaned
        found.setdefault(cleaned, meta)
    return found


class GdeltDiscovery:
    def __init__(
        self,
        storage: CrawlStateLookup,
        queue: QueueBackend,
        *,
        client: httpx.AsyncClient | None = None,
        fetch: FetchFn | None = None,
        sleep: Callable[[float], Awaitable[None]] | None = None,
        min_interval_s: float = _MIN_INTERVAL_S,
        max_retries: int = _MAX_RETRIES,
        endpoint: str = _ENDPOINT,
    ) -> None:
        self._storage = storage
        self._queue = queue
        self._client = client or httpx.AsyncClient(headers={"User-Agent": _UA})
        self._fetch = fetch or self._default_fetch
        self._sleep = sleep or asyncio.sleep
        self._min_interval_s = min_interval_s
        self._max_retries = max_retries
        self._endpoint = endpoint
        self._cache: dict[str, tuple[float, dict[str, dict[str, str]]]] = {}
        self._last_query = 0.0

    async def _default_fetch(self, url: str) -> GdeltResponse:
        response = await self._client.get(url, timeout=30.0)
        return GdeltResponse(
            status=response.status_code,
            content_type=response.headers.get("content-type", "").lower(),
            body=response.content,
        )

    async def seed(self, config: SiteConfig, limit: int = _MAX_ENQUEUED) -> int:
        """Enqueue unseen GDELT articles as metadata-backed discover jobs;
        returns the count enqueued. No gdelt block = nothing to do."""
        if config.gdelt is None:
            return 0
        entries = await self.entries(config)
        enqueued = 0
        for url, meta in entries.items():
            if enqueued >= limit:
                break
            if await self._storage.get_state(url) is not None:
                continue
            await self._queue.put(
                CrawlJob(
                    site_slug=config.slug,
                    url=url,
                    kind="discover",
                    document_meta=meta,
                ),
                browser=config.requires_js,
            )
            enqueued += 1
        if enqueued:
            metrics.DISCOVERED_LINKS.labels(config.slug).inc(enqueued)
            log.info(
                "gdelt_seeded",
                site=config.slug,
                enqueued=enqueued,
                articles=len(entries),
                sourcelang=config.gdelt.sourcelang,
            )
        return enqueued

    async def entries(self, config: SiteConfig) -> dict[str, dict[str, str]]:
        """Cached article-URL -> metadata map for the site's language
        window ({} when no gdelt block). The scheduler uses this to seed
        discover jobs and to re-attach metadata to refresh jobs."""
        if config.gdelt is None:
            return {}
        cached = self._cache.get(config.slug)
        if cached is not None and time.monotonic() - cached[0] < _TTL_S:
            return cached[1]
        found = await self._query(config)
        if found is None:
            # Cache the failure briefly: the 30s scheduler tick must not
            # hammer GDELT, but recovery should not wait a full day.
            self._cache[config.slug] = (time.monotonic() - (_TTL_S - _FAIL_RETRY_S), {})
            return {}
        self._cache[config.slug] = (time.monotonic(), found)
        if not found:
            # Empty is normal for small languages — informational.
            log.info("gdelt_empty", site=config.slug, sourcelang=config.gdelt.sourcelang)
        return found

    async def _query(self, config: SiteConfig) -> dict[str, dict[str, str]] | None:
        assert config.gdelt is not None
        url = build_query_url(self._endpoint, config.gdelt)
        last_error = "unknown"
        for attempt in range(self._max_retries + 1):
            await self._await_min_interval()
            try:
                response = await self._fetch(url)
            except Exception as exc:
                last_error = f"transport: {exc}"
            else:
                if response.status == 200 and "json" in response.content_type:
                    return parse_articles(response.body)
                last_error = (
                    f"status {response.status}"
                    if response.status != 200
                    else "plain text 200"
                )
            if attempt < self._max_retries:
                await self._sleep(min(_BACKOFF_MAX_S, _BACKOFF_BASE_S * 2**attempt))
        log.warning(
            "gdelt_fetch_failed",
            site=config.slug,
            sourcelang=config.gdelt.sourcelang,
            reason=last_error,
        )
        return None

    async def _await_min_interval(self) -> None:
        """Space every request (retries included) by the politeness floor."""
        elapsed = time.monotonic() - self._last_query
        if elapsed < self._min_interval_s:
            await self._sleep(self._min_interval_s - elapsed)
        self._last_query = time.monotonic()
