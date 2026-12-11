"""ApiFetcher — query the site's backend JSON API the way its own app does.

JS-SPA sites (the takealot class) render product data client-side from
JSON endpoints; the HTML page is bot-walled while the API serves its own
anonymous web visitors. This transport impersonates a browser at the
TLS/HTTP layer (curl_cffi impersonation - JA3/JA4 fingerprint, HTTP/2
settings, header order) and requests the declared endpoint. The page URL
stays the crawl unit: the product id is extracted from it with the
config's id_regex and substituted into the endpoint template.

Guardrails are unchanged: the worker's per-domain rate limiter, retries,
and circuit breaker all run before this fetcher is invoked, and only
public unauthenticated endpoints are declared in configs.
"""

from __future__ import annotations

import hashlib
import re
import time

from curl_cffi.requests import AsyncSession

from spiderforge.contracts.errors import (
    NetworkError,
    PermanentFetchError,
    RetryableFetchError,
)
from spiderforge.contracts.models import ApiSourceConfig, FetchRequest, FetchResult
from spiderforge.http.retry import is_retryable_status


def api_url_for(page_url: str, api: ApiSourceConfig) -> str | None:
    """The API URL for one page URL; None when the id cannot be extracted."""
    match = re.search(api.id_regex, page_url)
    if match is None:
        return None
    return api.product_url_template.replace("{id}", match.group(1))


def api_body_for(page_url: str, api: ApiSourceConfig) -> str | None:
    """The POST body with {id} substituted; None when there is no template."""
    if api.body_template is None:
        return None
    match = re.search(api.id_regex, page_url)
    if match is None:
        return None
    return api.body_template.replace("{id}", match.group(1))


class ApiFetcher:
    """Fetcher for one site's declared backend API.

    Device impersonation is the point: when the config declares no
    User-Agent, curl_cffi's impersonate profile supplies the browser's
    own UA (the site's polite crawler UA would be a dead giveaway to
    API-side bot detection).
    """

    def __init__(self, api: ApiSourceConfig) -> None:
        self._api = api
        self._headers = dict(api.headers)

    async def fetch(self, request: FetchRequest) -> FetchResult:
        api_url = api_url_for(request.url, self._api)
        if api_url is None:
            # The page URL carries no extractable id: URL-level failure.
            raise PermanentFetchError(request.url, "no api id in page url")
        start = time.monotonic()
        try:
            async with AsyncSession(
                impersonate=self._api.tls_profile, timeout=request.timeout_s
            ) as session:
                if self._api.method == "POST":
                    headers = dict(self._headers)
                    headers.setdefault("Content-Type", "application/json")
                    response = await session.post(
                        api_url,
                        headers=headers,
                        data=api_body_for(request.url, self._api),
                    )
                else:
                    response = await session.get(api_url, headers=self._headers)
        except Exception as exc:
            raise NetworkError(request.url, f"api error: {exc}") from exc

        status = response.status_code
        if is_retryable_status(status):
            raise RetryableFetchError(
                request.url, f"retryable HTTP {status}", status_code=status
            )
        if status >= 400:
            raise PermanentFetchError(
                request.url, f"permanent HTTP {status}", status_code=status
            )

        body = response.content
        return FetchResult(
            url=request.url,
            status_code=status,
            headers={str(k): str(v) for k, v in response.headers.items()},
            body=body,
            content_hash=hashlib.sha256(body).hexdigest(),
            fetch_ms=(time.monotonic() - start) * 1000.0,
        )
