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

import httpx

from spiderforge.contracts.errors import (
    FetchTimeoutError,
    NetworkError,
    PermanentFetchError,
    RetryableFetchError,
)
from spiderforge.contracts.models import FetchRequest, FetchResult, FetchSource
from spiderforge.http.retry import is_retryable_status, parse_retry_after


class StaticFetcher:
    def __init__(self, client: httpx.AsyncClient) -> None:
        self._client = client

    async def fetch(self, request: FetchRequest) -> FetchResult:
        headers = dict(request.headers)
        if request.etag:
            headers["If-None-Match"] = request.etag
        if request.last_modified:
            headers["If-Modified-Since"] = request.last_modified

        start = time.monotonic()
        try:
            response = await self._client.get(
                request.url, headers=headers, timeout=request.timeout_s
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
