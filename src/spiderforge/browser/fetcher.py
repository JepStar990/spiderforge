"""PlaywrightFetcher — dynamic extraction path for JS-heavy sites.

Renders the page in chromium and returns the post-JS DOM as bytes. Status
mapping is identical to the static fetcher (same retry contract).

Auth: site cookies are applied to the browser context before navigation.
A configured login flow runs in the browser ahead of the fetch and the
resulting session is reused until ``session_ttl_s`` expires.

Incremental crawling note: browsers cannot meaningfully send conditional
headers, so requires_js sites rely on the content-hash skip instead of
304s. This is by design and documented in docs/architecture.md.
"""

from __future__ import annotations

import hashlib
import os
import time
from typing import Literal, TypedDict

from playwright.async_api import Page
from playwright.async_api import TimeoutError as PlaywrightTimeout

from spiderforge.browser.pool import BrowserPool
from spiderforge.contracts.errors import (
    FetchTimeoutError,
    NetworkError,
    PermanentFetchError,
    RetryableFetchError,
)
from spiderforge.contracts.models import FetchRequest, FetchResult, LoginConfig
from spiderforge.http.retry import is_retryable_status, parse_retry_after
from spiderforge.monitoring import logging as slog

log = slog.get_logger("browser")


class _CookieParam(TypedDict, total=False):
    """Exact structural mirror of playwright's SetCookieParam.

    mypy only accepts structurally IDENTICAL TypedDicts, and playwright's
    definition lives in a private module — so this mirror must stay in
    sync with playwright._impl._api_structures.SetCookieParam.
    """

    name: str
    value: str
    url: str | None
    domain: str | None
    path: str | None
    expires: float | None
    httpOnly: bool | None
    secure: bool | None
    sameSite: Literal["Lax", "None", "Strict"] | None


class PlaywrightFetcher:
    def __init__(self, pool: BrowserPool) -> None:
        self._pool = pool
        self._last_login: dict[str, float] = {}

    async def fetch(self, request: FetchRequest) -> FetchResult:
        timeout_ms = int(request.timeout_s * 1000)
        start = time.monotonic()
        try:
            # Pages come from the context matching this fetch's proxy
            # (browsers attach proxies per context).
            async with self._pool.page(timeout_ms=timeout_ms, proxy=request.proxy) as page:
                if request.cookies:
                    await page.context.add_cookies(self._cookie_params(request))
                if request.login is not None and self._login_expired(
                    request.site_slug, request.login
                ):
                    await self._login(page, request)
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
                # Configured interactions (load-more buttons, tabs,
                # infinite scroll) run before the DOM is captured.
                if request.page_actions:
                    await self._run_actions(page, request)
                # Bounded settle: slow XHR grids and timer-driven JSON-LD
                # injection land after the DOM event. networkidle alone
                # misses pure-JS timers (no network activity), so wait
                # until the DOM stops changing, capped for ad-heavy pages.
                deadline = time.monotonic() + 10.0
                last_html = await page.content()
                await page.wait_for_timeout(750)
                while time.monotonic() < deadline:
                    current = await page.content()
                    if current == last_html:
                        break
                    last_html = current
                    await page.wait_for_timeout(750)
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

    # ------------------------------------------------------------ actions

    @staticmethod
    async def _run_actions(page: Page, request: FetchRequest) -> None:
        """Execute the site's configured page actions, in declaration order."""
        for action in request.page_actions:
            if action.kind == "click":
                for _ in range(action.count):
                    await page.click(action.selector)
            elif action.kind == "scroll":
                for _ in range(action.count):
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    # Give lazy-load handlers a beat to fetch before the
                    # next scroll or the DOM capture.
                    await page.wait_for_timeout(250)
            else:  # wait_for
                await page.wait_for_selector(action.selector)
            log.debug(
                "page_action",
                site=request.site_slug,
                kind=action.kind,
                selector=action.selector,
                count=action.count,
            )

    # ------------------------------------------------------------ auth

    @staticmethod
    def _cookie_params(request: FetchRequest) -> list[_CookieParam]:
        """Playwright cookie dicts: domain-scoped, or bound to the fetched URL."""
        params: list[_CookieParam] = []
        for cookie in request.cookies:
            if cookie.domain:
                params.append(
                    {
                        "name": cookie.name,
                        "value": cookie.value,
                        "domain": cookie.domain,
                        "path": cookie.path,
                    }
                )
            else:
                params.append(
                    {"name": cookie.name, "value": cookie.value, "url": request.url}
                )
        return params

    def _login_expired(self, site_slug: str, login: LoginConfig) -> bool:
        last = self._last_login.get(site_slug)
        if last is None:
            return True
        return (time.monotonic() - last) >= login.session_ttl_s

    async def _login(self, page: Page, request: FetchRequest) -> None:
        """Run the configured login flow; the session cookie lands in the
        browser context and is reused for the rest of the TTL window."""
        login = request.login
        assert login is not None
        username = os.environ.get(login.username_env)
        password = os.environ.get(login.password_env)
        if username is None or password is None:
            # Operator misconfiguration: loud, permanent, never retried.
            raise PermanentFetchError(
                request.url,
                f"auth: env vars {login.username_env!r} and {login.password_env!r} "
                "must both be set",
            )

        log.info(
            "auth.login",
            site=request.site_slug,
            login_url=login.login_url,
            ttl_s=login.session_ttl_s,
        )
        await page.goto(login.login_url, wait_until="domcontentloaded")
        await page.fill(login.username_selector, username)
        await page.fill(login.password_selector, password)
        await page.click(login.submit_selector)
        await page.wait_for_load_state("domcontentloaded")
        self._last_login[request.site_slug] = time.monotonic()
