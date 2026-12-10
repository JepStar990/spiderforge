"""Proxy transport: static and browser fetches through a real forwarding proxy."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest_asyncio

from spiderforge.browser.fetcher import PlaywrightFetcher
from spiderforge.browser.pool import BrowserPool
from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob, FetchRequest
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.queue import MemoryQueue
from tests.integration.fixture_server import FixtureServer, ProxyServer

SITE_YAML = """
slug: proxy-site
name: Proxy Site
version: 1
schema_version: 1
base_url: {base}
allowed_domains: ["127.0.0.1"]
urls:
  - {base}/page/hello
crawl_interval_seconds: 3600
proxy:
  urls:
    - {proxy}
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: css
        selector: "h1"
rate_limit:
  bucket: {rate: 100.0, burst: 50}
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
"""


def proxied_request(fixture_server: FixtureServer, proxy_server: ProxyServer, **overrides):
    base: dict[str, object] = {
        "url": f"{fixture_server.base_url}/page/hello",
        "site_slug": "proxy-site",
        "proxy": proxy_server.url,
    }
    base.update(overrides)
    return FetchRequest.model_validate(base)


class TestStaticFetcherProxy:
    async def test_proxied_fetch_goes_through_the_proxy(
        self, fixture_server: FixtureServer, proxy_server: ProxyServer, http_client
    ) -> None:
        proxy_client = httpx.AsyncClient(proxy=proxy_server.url)
        try:
            fetcher = StaticFetcher(
                http_client, proxy_clients={proxy_server.url: proxy_client}
            )
            result = await fetcher.fetch(proxied_request(fixture_server, proxy_server))
        finally:
            await proxy_client.aclose()

        assert result.status_code == 200
        assert b"Hello World" in (result.body or b"")
        assert proxy_server.hits >= 1  # the fetch really transited the proxy

    async def test_direct_fetch_never_touches_the_proxy(
        self, fixture_server: FixtureServer, proxy_server: ProxyServer, http_client
    ) -> None:
        fetcher = StaticFetcher(http_client)
        result = await fetcher.fetch(
            FetchRequest(url=f"{fixture_server.base_url}/page/hello", site_slug="direct")
        )
        assert result.status_code == 200
        assert b"Hello World" in (result.body or b"")
        assert proxy_server.hits == 0


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def pool() -> BrowserPool:
    browser_pool = BrowserPool(budget=1)
    await browser_pool.start()
    yield browser_pool
    await browser_pool.stop()


class TestPlaywrightFetcherProxy:
    async def test_browser_fetch_goes_through_the_proxy(
        self, pool, fixture_server: FixtureServer, proxy_server: ProxyServer
    ) -> None:
        fetcher = PlaywrightFetcher(pool)
        result = await fetcher.fetch(
            FetchRequest.model_validate(
                {
                    "url": f"{fixture_server.base_url}/page/js",
                    "site_slug": "js-proxy",
                    "timeout_s": 15.0,
                    "proxy": proxy_server.url,
                }
            )
        )
        assert result.status_code == 200
        assert b"Rendered by JavaScript" in (result.body or b"")
        assert proxy_server.hits >= 1

    async def test_direct_browser_fetch_skips_proxy(
        self, pool, fixture_server: FixtureServer, proxy_server: ProxyServer
    ) -> None:
        fetcher = PlaywrightFetcher(pool)
        result = await fetcher.fetch(
            FetchRequest(
                url=f"{fixture_server.base_url}/page/js",
                site_slug="js-direct",
                timeout_s=15.0,
            )
        )
        assert result.status_code == 200
        assert b"Rendered by JavaScript" in (result.body or b"")
        assert proxy_server.hits == 0


class TestWorkerProxy:
    async def test_worker_routes_configured_proxy_for_pages_and_robots(
        self,
        fixture_server: FixtureServer,
        proxy_server: ProxyServer,
        repository,
        http_client,
        tmp_path: Path,
    ) -> None:
        content = (
            SITE_YAML.replace("{base}", fixture_server.base_url)
            .replace("{proxy}", proxy_server.url)
        )
        (tmp_path / "proxy-site.yaml").write_text(content)
        registry = SiteRegistry(tmp_path)

        proxy_client = httpx.AsyncClient(proxy=proxy_server.url)
        try:
            queue = MemoryQueue()
            worker = CrawlWorker(
                queue,
                repository,
                build_limiter(registry.all()),
                registry,
                StaticFetcher(http_client, proxy_clients={proxy_server.url: proxy_client}),
                RobotsCache(http_client, proxy_clients={proxy_server.url: proxy_client}),
                concurrency=1,
            )
            url = f"{fixture_server.base_url}/page/hello"
            await worker.process(CrawlJob(site_slug="proxy-site", url=url))
        finally:
            await proxy_client.aclose()

        state = await repository.get_state(url)
        assert state is not None
        assert state.content_hash
        # robots.txt (404 -> no rules) and the page itself: both via proxy.
        assert proxy_server.hits >= 2
