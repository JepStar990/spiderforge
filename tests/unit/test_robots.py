"""RobotsCache: rule matching, caching, and the failure policy."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import httpx
import pytest

from spiderforge.http.robots import RobotsCache

URL = "https://shop.example.com/private/x"
ROBOTS_URL = "https://shop.example.com/robots.txt"

Handler = Callable[[httpx.Request], Awaitable[httpx.Response]]


def make_cache(
    handler: Handler, *, ttl_s: float = 3600.0
) -> tuple[RobotsCache, list[str]]:
    """RobotsCache over a mock transport; returns the URLs it requested."""
    requests: list[str] = []

    async def tracking(request: httpx.Request) -> httpx.Response:
        requests.append(str(request.url))
        return await handler(request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(tracking))
    return RobotsCache(client, ttl_s=ttl_s), requests


def robots_handler(body: str) -> Handler:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=body)

    return handler


def status_handler(status: int) -> Handler:
    async def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(status)

    return handler


class TestRuleMatching:
    async def test_disallowed_path_is_denied(self) -> None:
        cache, seen = make_cache(robots_handler("User-agent: *\nDisallow: /private\n"))
        assert not await cache.allowed(URL)
        assert await cache.allowed("https://shop.example.com/public/x")
        assert seen == [ROBOTS_URL]  # one fetch, served from cache after

    async def test_allow_rule_before_disallow_overrides_it(self) -> None:
        # robotparser matches in file order: the Allow line must come first,
        # which is the convention sites follow.
        body = "User-agent: *\nAllow: /private/open\nDisallow: /private\n"
        cache, _ = make_cache(robots_handler(body))
        assert not await cache.allowed("https://shop.example.com/private/x")
        assert await cache.allowed("https://shop.example.com/private/open/x")

    async def test_user_agent_specific_group_is_honoured(self) -> None:
        body = "User-agent: SpiderforgeBot\nDisallow: /\n\nUser-agent: *\nDisallow:\n"
        cache, _ = make_cache(robots_handler(body))
        assert not await cache.allowed(URL, user_agent="SpiderforgeBot/0.1")
        assert await cache.allowed(URL, user_agent="OtherBot/1.0")

    async def test_no_matching_group_allows(self) -> None:
        cache, _ = make_cache(robots_handler("User-agent: OtherBot\nDisallow: /\n"))
        assert await cache.allowed(URL)


class TestFailurePolicy:
    @pytest.mark.parametrize("status", [404, 410, 400])
    async def test_4xx_means_no_rules(self, status: int) -> None:
        cache, _ = make_cache(status_handler(status))
        assert await cache.allowed(URL)

    @pytest.mark.parametrize("status", [401, 403, 500, 503])
    async def test_denied_or_server_error_fails_closed(self, status: int) -> None:
        cache, _ = make_cache(status_handler(status))
        assert not await cache.allowed(URL)

    async def test_network_error_fails_closed(self) -> None:
        async def boom(_: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("refused")

        cache, _ = make_cache(boom)
        assert not await cache.allowed(URL)


class TestCaching:
    async def test_second_call_uses_cache(self) -> None:
        cache, seen = make_cache(robots_handler("User-agent: *\nDisallow: /\n"))
        await cache.allowed(URL)
        await cache.allowed(URL)
        assert seen == [ROBOTS_URL]

    async def test_entry_expires_after_ttl(self) -> None:
        cache, seen = make_cache(robots_handler("User-agent: *\nDisallow: /\n"), ttl_s=0)
        await cache.allowed(URL)
        await cache.allowed(URL)
        assert seen == [ROBOTS_URL, ROBOTS_URL]

    async def test_rules_cached_per_origin(self) -> None:
        cache, seen = make_cache(robots_handler("User-agent: *\nDisallow: /\n"))
        await cache.allowed(URL)
        await cache.allowed("https://other.example.com/x")
        assert seen == [ROBOTS_URL, "https://other.example.com/robots.txt"]
