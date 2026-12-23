"""API-based URL discovery — harvest page URLs from open search endpoints.

SPA catalogs with no sitemap product URLs (superbalist first, issue #53):
the site's own search API is open, paginated, and carries each product's
page path. The scheduler pages through it daily (capped, cached,
on-site filtered) and enqueues unseen URLs as discover jobs; the normal
crawl path takes over from there. Requests go through the
device-impersonated transport (curl_cffi), the same layer the
api-source fetcher uses.
"""

from __future__ import annotations

import json
import time
from collections.abc import Awaitable, Callable
from typing import cast
from urllib.parse import urljoin

import jmespath

from spiderforge.contracts.models import CrawlJob, SiteConfig
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.pipeline.sitemaps import on_site
from spiderforge.ports import CrawlStateLookup, QueueBackend

log = slog.get_logger("pipeline")

_TTL_S = 86400.0  # one harvest per site per day
_MAX_ENQUEUED = 200  # daily intake, same as sitemap ingestion

_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

FetchFn = Callable[..., Awaitable[bytes]]  # url, plus method/headers/body kwargs


async def _fetch_page(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    body: str | None = None,
) -> bytes:
    """Device-impersonated fetch for discovery endpoints (GET or POST)."""
    from curl_cffi.requests import AsyncSession

    request_headers = {"User-Agent": _UA, "Accept": "application/json"}
    if headers:
        request_headers.update(headers)
    async with AsyncSession(impersonate="chrome", timeout=30.0) as session:
        if method == "POST":
            response = await session.post(
                url,
                headers={**request_headers, "Content-Type": "application/json"},
                data=body or "",
            )
        else:
            response = await session.get(url, headers=request_headers)
    if response.status_code != 200:
        raise RuntimeError(f"discovery fetch status {response.status_code}")
    return cast(bytes, response.content)


class ApiDiscovery:
    def __init__(
        self,
        storage: CrawlStateLookup,
        queue: QueueBackend,
        fetch: FetchFn | None = None,
    ) -> None:
        self._storage = storage
        self._queue = queue
        self._fetch = fetch or _fetch_page
        self._cache: dict[str, tuple[float, list[str]]] = {}

    async def seed(self, config: SiteConfig) -> int:
        """Harvest unseen page URLs from the site's search API; returns the
        count enqueued. No api_discovery declared = nothing to do."""
        if config.api_discovery is None:
            return 0
        urls = await self._harvest(config)
        enqueued = 0
        for url in urls:
            if enqueued >= _MAX_ENQUEUED:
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
                "api_discovery_seeded",
                site=config.slug,
                enqueued=enqueued,
                harvested=len(urls),
            )
        return enqueued

    async def _harvest(self, config: SiteConfig) -> list[str]:
        disc = config.api_discovery
        assert disc is not None
        cached = self._cache.get(config.slug)
        if cached is not None and time.monotonic() - cached[0] < _TTL_S:
            return cached[1]
        found: list[str] = []
        for page in range(1, disc.max_pages + 1):
            url = disc.url_template.replace("{page}", str(page))
            request_body = None
            if disc.body_template is not None:
                request_body = disc.body_template.replace("{page}", str(page))
            try:
                body = await self._fetch(
                    url, method=disc.method, headers=disc.headers, body=request_body
                )
                paths = jmespath.search(disc.url_field, json.loads(body))
            except Exception as exc:
                log.warning(
                    "api_discovery_fetch_failed",
                    site=config.slug,
                    page=page,
                    error=str(exc),
                )
                continue
            if not isinstance(paths, list):
                continue
            for path in paths:
                if isinstance(path, str) and path:
                    found.append(urljoin(config.base_url + "/", path))
        found = [
            u for u in dict.fromkeys(found) if on_site(u, config.effective_domains())
        ]
        self._cache[config.slug] = (time.monotonic(), found)
        if not found:
            log.warning("api_discovery_empty", site=config.slug)
        return found
