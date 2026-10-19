"""StaticFetcher against the live fixture server — the retry contract."""

from __future__ import annotations

import pytest

from spiderforge.contracts.errors import (
    FetchTimeoutError,
    NetworkError,
    PermanentFetchError,
    RetryableFetchError,
)
from spiderforge.contracts.models import FetchRequest, FetchSource
from spiderforge.http import StaticFetcher


def request(url: str, **overrides: object) -> FetchRequest:
    base: dict[str, object] = {"url": url, "site_slug": "fixture"}
    base.update(overrides)
    return FetchRequest.model_validate(base)


class TestStaticFetcher:
    async def test_200_captures_hash_etag_last_modified(
        self, http_client, fixture_server
    ) -> None:
        fetcher = StaticFetcher(http_client)
        result = await fetcher.fetch(request(f"{fixture_server.base_url}/page/hello"))
        assert result.status_code == 200
        assert result.content_hash and len(result.content_hash) == 64
        assert result.etag
        assert result.last_modified
        assert result.body

    async def test_conditional_request_yields_304(
        self, http_client, fixture_server
    ) -> None:
        fetcher = StaticFetcher(http_client)
        first = await fetcher.fetch(request(f"{fixture_server.base_url}/page/hello"))
        second = await fetcher.fetch(
            request(f"{fixture_server.base_url}/page/hello", etag=first.etag)
        )
        assert second.status_code == 304
        assert second.source == FetchSource.NOT_MODIFIED
        assert second.body is None  # zero bytes transferred

    async def test_429_raises_retryable_with_retry_after(
        self, http_client, fixture_server
    ) -> None:
        fetcher = StaticFetcher(http_client)
        with pytest.raises(RetryableFetchError) as excinfo:
            await fetcher.fetch(request(f"{fixture_server.base_url}/rate-limited"))
        assert excinfo.value.status_code == 429
        assert excinfo.value.retry_after == 2.0

    async def test_500_raises_retryable(self, http_client, fixture_server) -> None:
        fetcher = StaticFetcher(http_client)
        with pytest.raises(RetryableFetchError) as excinfo:
            await fetcher.fetch(request(f"{fixture_server.base_url}/errors/sustained"))
        assert excinfo.value.status_code == 503

    async def test_404_raises_permanent(self, http_client, fixture_server) -> None:
        fetcher = StaticFetcher(http_client)
        with pytest.raises(PermanentFetchError) as excinfo:
            await fetcher.fetch(request(f"{fixture_server.base_url}/missing"))
        assert excinfo.value.status_code == 404

    async def test_timeout_raises_fetch_timeout(self, http_client, fixture_server) -> None:
        fetcher = StaticFetcher(http_client)
        with pytest.raises(FetchTimeoutError):
            await fetcher.fetch(
                request(f"{fixture_server.base_url}/slow", timeout_s=0.1)
            )

    async def test_connection_refused_raises_network_error(self, http_client) -> None:
        fetcher = StaticFetcher(http_client)
        with pytest.raises(NetworkError):
            # Nothing listens on this port.
            await fetcher.fetch(request("http://127.0.0.1:1/nothing"))
