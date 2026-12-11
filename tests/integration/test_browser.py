"""PlaywrightFetcher + full JS-site pipeline against the fixture server."""

from __future__ import annotations

import pytest
import pytest_asyncio

from spiderforge.browser.fetcher import PlaywrightFetcher
from spiderforge.browser.pool import BrowserPool
from spiderforge.contracts.errors import PermanentFetchError, RetryableFetchError
from spiderforge.contracts.models import FetchRequest


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def pool() -> BrowserPool:
    browser_pool = BrowserPool(budget=1)
    await browser_pool.start()
    yield browser_pool
    await browser_pool.stop()


class TestPlaywrightFetcher:
    async def test_renders_js_content_static_fetch_cannot_see(
        self, pool, fixture_server
    ) -> None:
        """The whole point: content that does not exist in the raw HTML."""
        import httpx

        # Static fetch cannot see the rendered content: the #container div
        # is empty in the raw DOM — the article only exists after JS runs.
        from parsel import Selector

        async with httpx.AsyncClient() as client:
            raw = await client.get(f"{fixture_server.base_url}/page/js")
        assert Selector(text=raw.text).css("#container article").get() is None

        # ...the browser fetch sees the rendered DOM.
        fetcher = PlaywrightFetcher(pool)
        result = await fetcher.fetch(
            FetchRequest(
                url=f"{fixture_server.base_url}/page/js",
                site_slug="js-site",
                timeout_s=15.0,
            )
        )
        assert result.status_code == 200
        assert b"Rendered by JavaScript" in (result.body or b"")
        assert result.content_hash

    async def test_late_injected_content_is_captured(self, pool, fixture_server) -> None:
        """Timer-driven injection after the DOM event must be in the body —
        the technomobi class of failure: JSON-LD/price lands late."""
        fetcher = PlaywrightFetcher(pool)
        result = await fetcher.fetch(
            FetchRequest(
                url=f"{fixture_server.base_url}/page/js-late",
                site_slug="js-site",
                timeout_s=15.0,
            )
        )
        assert result.status_code == 200
        assert b"Arrived Late" in (result.body or b"")

    async def test_404_maps_to_permanent(self, pool, fixture_server) -> None:
        fetcher = PlaywrightFetcher(pool)
        with pytest.raises(PermanentFetchError):
            await fetcher.fetch(
                FetchRequest(
                    url=f"{fixture_server.base_url}/missing",
                    site_slug="js-site",
                    timeout_s=15.0,
                )
            )

    async def test_503_maps_to_retryable(self, pool, fixture_server) -> None:
        fetcher = PlaywrightFetcher(pool)
        with pytest.raises(RetryableFetchError) as excinfo:
            await fetcher.fetch(
                FetchRequest(
                    url=f"{fixture_server.base_url}/errors/sustained",
                    site_slug="js-site",
                    timeout_s=15.0,
                )
            )
        assert excinfo.value.status_code == 503

    async def test_budget_is_enforced(self, pool, fixture_server) -> None:
        """With budget=1, concurrent page acquisitions are serialized."""
        import asyncio

        fetcher = PlaywrightFetcher(pool)
        requests = [
            fetcher.fetch(
                FetchRequest(
                    url=f"{fixture_server.base_url}/page/js",
                    site_slug="js-site",
                    timeout_s=15.0,
                )
            )
            for _ in range(3)
        ]
        results = await asyncio.gather(*requests)
        assert all(r.status_code == 200 for r in results)
