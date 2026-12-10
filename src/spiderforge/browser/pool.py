"""Budgeted Playwright browser pool.

One chromium instance per process, N concurrent pages (the budget — 1 on
memory-constrained hosts). Deterministic rendering: fixed viewport, locale,
timezone; images/fonts/media are blocked so rendering noise cannot leak into
extraction and page loads stay fast. The pool is async-safe: acquire/release
behind a semaphore.

Browsers attach proxies per context, so the pool keeps one context per
distinct proxy URL (plus one for direct connections) and hands out pages
from the right context — sites that share a proxy share a context (ADR
0004). Auth cookies and login sessions live in those contexts.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from playwright.async_api import Browser, BrowserContext, Page, Route, async_playwright

from spiderforge.monitoring import logging as slog

log = slog.get_logger("browser")

_DIRECT = "direct"


class BrowserPool:
    def __init__(self, budget: int = 1, default_timeout_ms: int = 30_000) -> None:
        self._budget = budget
        self._timeout_ms = default_timeout_ms
        self._semaphore = asyncio.Semaphore(budget)
        self._browser: Browser | None = None
        self._contexts: dict[str, BrowserContext] = {}

    async def start(self) -> None:
        playwright = await async_playwright().start()
        self._playwright = playwright
        self._browser = await playwright.chromium.launch(headless=True)
        log.info("browser_pool.started", budget=self._budget)

    async def _context_for(self, proxy: str | None) -> BrowserContext:
        """The context for a proxy URL — created lazily, cached forever."""
        key = proxy or _DIRECT
        existing = self._contexts.get(key)
        if existing is not None:
            return existing
        assert self._browser is not None
        context = await self._browser.new_context(
            viewport={"width": 1280, "height": 800},
            locale="en-US",
            timezone_id="UTC",
            user_agent=(
                "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            proxy={"server": proxy} if proxy else None,
        )
        # Block heavy, non-essential resources: no rendering variance, no waste.
        await context.route(
            "**/*",
            self._block_resources,
        )
        self._contexts[key] = context
        log.info("browser_pool.context_created", proxy=key)
        return context

    async def _block_resources(self, route: Route) -> None:
        resource_type = route.request.resource_type
        if resource_type in {"image", "font", "media", "stylesheet"}:
            await route.abort()
        else:
            await route.continue_()

    async def stop(self) -> None:
        if self._browser is not None:
            await self._browser.close()
        if hasattr(self, "_playwright"):
            await self._playwright.stop()

    @asynccontextmanager
    async def page(
        self,
        timeout_ms: int | None = None,
        *,
        proxy: str | None = None,
    ) -> AsyncIterator[Page]:
        """Yield a page from the context matching the proxy (or direct),
        bounded by the pool budget. Closes it on exit."""
        context = await self._context_for(proxy)
        await self._semaphore.acquire()
        page: Page | None = None
        try:
            page = await context.new_page()
            page.set_default_timeout(timeout_ms or self._timeout_ms)
            yield page
        finally:
            if page is not None and not page.is_closed():
                await page.close()
            self._semaphore.release()
