"""Static fetcher — conditional GETs, 304 handling, hash computation.

Outcome mapping (the retry contract):
  304                     -> FetchResult(source=NOT_MODIFIED)     [incremental win]
  2xx                     -> FetchResult with body + content_hash
  429/500/502/503         -> RetryableFetchError (Retry-After carried)
  404/403                 -> PermanentFetchError  -> URL goes DEAD
  other 4xx/5xx           -> PermanentFetchError  -> URL goes ERROR
  connect/read timeout    -> FetchTimeoutError    -> retryable
  DNS/conn refused/reset  -> NetworkError         -> retryable
"""

from __future__ import annotations

import hashlib
import time
from urllib.parse import urlparse

import httpx

from spiderforge.contracts.errors import (
    FetchTimeoutError,
    NetworkError,
    PermanentFetchError,
    RetryableFetchError,
)
from spiderforge.contracts.models import (
    AuthCookie,
    FetchRequest,
    FetchResult,
    FetchSource,
)
from spiderforge.http.retry import is_retryable_status, parse_retry_after


def cookie_header(url: str, cookies: list[AuthCookie]) -> str | None:
    """Build the Cookie header for one request from a site's auth cookies.

    Domain/path matching per RFC 6265 basics: a leading-dot domain matches
    the host and its subdomains, a bare domain matches the host exactly,
    and a cookie is sent only for paths it covers. Domainless cookies
    bind to the fetched URL's host. Returns None when nothing matches.

    The client is shared across sites, so cookies can never be attached
    to it (they would leak between sites) — hence a plain header here.
    """
    parsed = urlparse(url)
    host = parsed.hostname or ""
    path = parsed.path or "/"
    pairs: list[str] = []
    for cookie in cookies:
        domain = cookie.domain or host
        if domain.startswith("."):
            if host != domain[1:] and not host.endswith(domain):
                continue
        elif host != domain:
            continue
        if not path.startswith(cookie.path or "/"):
            continue
        pairs.append(f"{cookie.name}={cookie.value}")
    return "; ".join(pairs) if pairs else None


class StaticFetcher:
    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        proxy_clients: dict[str, httpx.AsyncClient] | None = None,
    ) -> None:
        self._client = client
        self._proxy_clients = proxy_clients or {}

    async def fetch(self, request: FetchRequest) -> FetchResult:
        headers = dict(request.headers)
        if request.etag:
            headers["If-None-Match"] = request.etag
        if request.last_modified:
            headers["If-Modified-Since"] = request.last_modified

        # Site auth cookies (per-request cookie jars are deprecated in
        # httpx, and the shared client must never hold site cookies).
        if request.cookies:
            cookie = cookie_header(request.url, request.cookies)
            if cookie:
                headers["Cookie"] = cookie

        # httpx proxies are per-client: a proxied fetch goes through the
        # client built for exactly that proxy URL (ADR 0004). A proxy URL
        # without a client is a wiring bug — never a silent direct fetch.
        proxy = request.proxy
        client = self._proxy_clients.get(proxy) if proxy else self._client
        if client is None:
            raise NetworkError(
                request.url, f"no transport client for proxy {proxy!r}"
            )

        start = time.monotonic()
        try:
            response = await client.get(
                request.url,
                headers=headers,
                timeout=request.timeout_s,
            )
        except httpx.TimeoutException as exc:
            raise FetchTimeoutError(request.url, "timeout") from exc
        except httpx.RequestError as exc:
            raise NetworkError(request.url, f"network error: {exc}") from exc
        fetch_ms = (time.monotonic() - start) * 1000.0

        status = response.status_code
        if status == 304:
            return FetchResult(
                url=request.url,
                status_code=304,
                headers=dict(response.headers),
                source=FetchSource.NOT_MODIFIED,
                fetch_ms=fetch_ms,
            )

        if is_retryable_status(status):
            raise RetryableFetchError(
                request.url,
                f"retryable HTTP {status}",
                status_code=status,
                retry_after=parse_retry_after(response.headers.get("retry-after")),
            )

        body = response.content
        if status >= 400:
            raise PermanentFetchError(
                request.url, f"permanent HTTP {status}", status_code=status
            )

        return FetchResult(
            url=request.url,
            status_code=status,
            headers=dict(response.headers),
            body=body,
            content_hash=hashlib.sha256(body).hexdigest(),
            etag=response.headers.get("etag"),
            last_modified=response.headers.get("last-modified"),
            fetch_ms=fetch_ms,
        )
