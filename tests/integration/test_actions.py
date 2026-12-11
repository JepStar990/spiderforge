"""Browser page actions: click / scroll / wait_for executed before extraction."""

from __future__ import annotations

import pytest_asyncio
from parsel import Selector

from spiderforge.browser.fetcher import PlaywrightFetcher
from spiderforge.browser.pool import BrowserPool
from spiderforge.contracts.models import FetchRequest, PageActionConfig
from tests.integration.fixture_server import FixtureServer


@pytest_asyncio.fixture(scope="module", loop_scope="session")
async def pool() -> BrowserPool:
    browser_pool = BrowserPool(budget=1)
    await browser_pool.start()
    yield browser_pool
    await browser_pool.stop()


def action(kind: str, selector: str, count: int = 1) -> PageActionConfig:
    return PageActionConfig(kind=kind, selector=selector, count=count)


def request(fixture_server: FixtureServer, path: str, **overrides: object) -> FetchRequest:
    base: dict[str, object] = {
        "url": f"{fixture_server.base_url}{path}",
        "site_slug": "actions-site",
        "timeout_s": 15.0,
    }
    base.update(overrides)
    return FetchRequest.model_validate(base)


def rendered(body: bytes | None, css: str) -> bool:
    """Whether the RENDERED DOM contains the node — script source that
    merely mentions the content in a string literal does not count."""
    selector = Selector(text=(body or b"").decode(errors="replace"))
    return selector.css(css).get() is not None


class TestPageActions:
    async def test_click_reveals_content_behind_load_more(
        self, pool, fixture_server: FixtureServer
    ) -> None:
        fetcher = PlaywrightFetcher(pool)
        without = await fetcher.fetch(request(fixture_server, "/page/js-click"))
        assert not rendered(without.body, "#container article")

        with_click = await fetcher.fetch(
            request(
                fixture_server,
                "/page/js-click",
                page_actions=[action("click", "#load-more")],
            )
        )
        assert rendered(with_click.body, "#container article")

    async def test_wait_for_captures_late_content(
        self, pool, fixture_server: FixtureServer
    ) -> None:
        fetcher = PlaywrightFetcher(pool)
        # Within the settle window the default fetch already sees it.
        settled = await fetcher.fetch(request(fixture_server, "/page/js-late"))
        assert rendered(settled.body, "#container article")

        # Past the settle cap, only an explicit wait_for reaches it.
        without = await fetcher.fetch(request(fixture_server, "/page/js-slow-late"))
        assert not rendered(without.body, "#container article")
        waited = await fetcher.fetch(
            request(
                fixture_server,
                "/page/js-slow-late",
                page_actions=[action("wait_for", "#container article")],
            )
        )
        assert rendered(waited.body, "#container article")

    async def test_scroll_triggers_infinite_scroll_load(
        self, pool, fixture_server: FixtureServer
    ) -> None:
        fetcher = PlaywrightFetcher(pool)
        without = await fetcher.fetch(request(fixture_server, "/page/js-scroll"))
        assert not rendered(without.body, "#extra h1")

        scrolled = await fetcher.fetch(
            request(
                fixture_server,
                "/page/js-scroll",
                page_actions=[action("scroll", "body")],
            )
        )
        assert rendered(scrolled.body, "#extra h1")

    async def test_actions_run_in_declaration_order(
        self, pool, fixture_server: FixtureServer
    ) -> None:
        """click before wait_for: the wait targets click-revealed content."""
        fetcher = PlaywrightFetcher(pool)
        result = await fetcher.fetch(
            request(
                fixture_server,
                "/page/js-click",
                page_actions=[
                    action("click", "#load-more"),
                    action("wait_for", "#container article"),
                ],
            )
        )
        assert rendered(result.body, "#container article")
