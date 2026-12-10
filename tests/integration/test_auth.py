"""Auth transport: cookies on both fetchers, browser login flow, worker wiring."""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from spiderforge.browser.fetcher import PlaywrightFetcher
from spiderforge.browser.pool import BrowserPool
from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.errors import PermanentFetchError
from spiderforge.contracts.models import (
    AuthCookie,
    CrawlJob,
    FetchRequest,
    LoginConfig,
)
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.queue import MemoryQueue
from tests.integration.fixture_server import FixtureServer

SESSION_COOKIE = AuthCookie(name="session", value="letmein", domain="127.0.0.1")

GATED_SITE_YAML = """
slug: gated-site
name: Gated Site
version: 1
schema_version: 1
base_url: {base}
allowed_domains: ["127.0.0.1"]
urls:
  - {base}/page/auth-gated
crawl_interval_seconds: 3600
auth:
  cookies:
    - name: session
      value: letmein
      domain: 127.0.0.1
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


class TestStaticFetcherAuth:
    async def test_cookies_are_sent(
        self, fixture_server: FixtureServer, http_client
    ) -> None:
        fetcher = StaticFetcher(http_client)
        result = await fetcher.fetch(
            FetchRequest(
                url=f"{fixture_server.base_url}/page/cookies",
                site_slug="cookie-site",
                cookies=[SESSION_COOKIE],
            )
        )
        assert result.body == b"cookie:session=letmein"

    async def test_no_cookies_by_default(
        self, fixture_server: FixtureServer, http_client
    ) -> None:
        fetcher = StaticFetcher(http_client)
        result = await fetcher.fetch(
            FetchRequest(
                url=f"{fixture_server.base_url}/page/cookies",
                site_slug="cookie-site",
            )
        )
        assert result.body == b"cookie:"


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def pool() -> BrowserPool:
    browser_pool = BrowserPool(budget=1)
    await browser_pool.start()
    yield browser_pool
    await browser_pool.stop()


class TestPlaywrightFetcherAuth:
    async def test_gated_page_403_without_cookies(
        self, pool, fixture_server: FixtureServer
    ) -> None:
        fetcher = PlaywrightFetcher(pool)
        with pytest.raises(PermanentFetchError) as excinfo:
            await fetcher.fetch(
                FetchRequest(
                    url=f"{fixture_server.base_url}/page/auth-gated",
                    site_slug="js-site",
                    timeout_s=15.0,
                )
            )
        assert excinfo.value.status_code == 403

    async def test_gated_page_renders_with_cookies(
        self, pool, fixture_server: FixtureServer
    ) -> None:
        fetcher = PlaywrightFetcher(pool)
        result = await fetcher.fetch(
            FetchRequest(
                url=f"{fixture_server.base_url}/page/auth-gated",
                site_slug="js-site",
                timeout_s=15.0,
                cookies=[SESSION_COOKIE],
            )
        )
        assert result.status_code == 200
        assert b"Members Only" in (result.body or b"")

    async def test_login_flow_gains_access_and_session_is_reused(
        self, pool, fixture_server: FixtureServer, monkeypatch
    ) -> None:
        monkeypatch.setenv("GATED_USER", "tester")
        monkeypatch.setenv("GATED_PASS", "correct-horse")
        fetcher = PlaywrightFetcher(pool)
        request = FetchRequest(
            url=f"{fixture_server.base_url}/page/auth-gated",
            site_slug="login-site",
            timeout_s=15.0,
            login=LoginConfig.model_validate(
                {
                    "login_url": f"{fixture_server.base_url}/login",
                    "username_env": "GATED_USER",
                    "password_env": "GATED_PASS",
                    "username_selector": "#username",
                    "password_selector": "#password",
                    "submit_selector": "#submit",
                }
            ),
        )

        first = await fetcher.fetch(request)
        assert first.status_code == 200
        assert b"Members Only" in (first.body or b"")
        assert fixture_server.login_count == 1

        # Session cookie from the first login: no second login within the TTL.
        second = await fetcher.fetch(request)
        assert second.status_code == 200
        assert fixture_server.login_count == 1

    async def test_login_without_env_credentials_is_loud(
        self, pool, fixture_server: FixtureServer, monkeypatch
    ) -> None:
        monkeypatch.delenv("GATED_USER", raising=False)
        monkeypatch.delenv("GATED_PASS", raising=False)
        fetcher = PlaywrightFetcher(pool)
        with pytest.raises(PermanentFetchError, match="must both be set"):
            await fetcher.fetch(
                FetchRequest(
                    url=f"{fixture_server.base_url}/page/auth-gated",
                    site_slug="login-site",
                    timeout_s=15.0,
                    login=LoginConfig.model_validate(
                        {
                            "login_url": f"{fixture_server.base_url}/login",
                            "username_env": "GATED_USER",
                            "password_env": "GATED_PASS",
                            "username_selector": "#username",
                            "password_selector": "#password",
                            "submit_selector": "#submit",
                        }
                    ),
                )
            )


class TestWorkerAuth:
    async def test_worker_crawls_gated_site_with_configured_cookies(
        self,
        fixture_server: FixtureServer,
        repository,
        http_client,
        tmp_path: Path,
    ) -> None:
        content = GATED_SITE_YAML.replace("{base}", fixture_server.base_url)
        (tmp_path / "gated-site.yaml").write_text(content)
        registry = SiteRegistry(tmp_path)

        queue = MemoryQueue()
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            concurrency=1,
        )

        url = f"{fixture_server.base_url}/page/auth-gated"
        await worker.process(CrawlJob(site_slug="gated-site", url=url))

        state = await repository.get_state(url)
        assert state is not None
        # Without the auth cookie the page would 403 and the URL would go
        # DEAD with no content hash — the cookie made it crawlable.
        assert state.content_hash
        assert state.state.value == "active"
