"""PlaywrightFetcher — dynamic extraction path for JS-heavy sites.

Renders the page in chromium and returns the post-JS DOM as bytes. Status
mapping is identical to the static fetcher (same retry contract).

Incremental crawling note: browsers cannot meaningfully send conditional
headers, so requires_js sites rely on the content-hash skip instead of
304s. This is by design and documented in docs/architecture.md.
"""

from __future__ import annotations

import hashlib
import time

from playwright.async_api import TimeoutError as PlaywrightTimeout

from spiderforge.browser.pool import BrowserPool
from spiderforge.contracts.errors import (
    FetchTimeoutError,
    NetworkError,
    PermanentFetchError,
    RetryableFetchError,
)
from spiderforge.contracts.models import FetchRequest, FetchResult
from spiderforge.http.retry import is_retryable_status, parse_retry_after


class PlaywrightFetcher:
    def __init__(self, pool: BrowserPool) -> None:
        self._pool = pool

    async def fetch(self, request: FetchRequest) -> FetchResult:
        timeout_ms = int(request.timeout_s * 1000)
        start = time.monotonic()
        try:
            async with self._pool.page(timeout_ms=timeout_ms) as page:
                response = await page.goto(
                    request.url, wait_until="domcontentloaded", timeout=timeout_ms
                )
                status = response.status if response is not None else 200
                if is_retryable_status(status):
                    retry_after = None
                    if response is not None:
                        retry_after = parse_retry_after(
                            response.headers.get("retry-after")
                        )
                    raise RetryableFetchError(
                        request.url,
                        f"retryable HTTP {status}",
                        status_code=status,
                        retry_after=retry_after,
                    )
                if status >= 400:
                    raise PermanentFetchError(
                        request.url, f"permanent HTTP {status}", status_code=status
                    )
                body = (await page.content()).encode()
        except PlaywrightTimeout as exc:
            raise FetchTimeoutError(request.url, "render timeout") from exc
        except RetryableFetchError:
            raise
        except PermanentFetchError:
            raise
        except Exception as exc:
            raise NetworkError(request.url, f"browser error: {exc}") from exc

        return FetchResult(
            url=request.url,
            status_code=status,
            body=body,
            content_hash=hashlib.sha256(body).hexdigest(),
            fetch_ms=(time.monotonic() - start) * 1000.0,
        )
