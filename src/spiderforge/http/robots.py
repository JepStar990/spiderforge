"""robots.txt enforcement — polite crawling by default.

Rules are fetched once per origin and cached for a TTL. The worker asks
``allowed()`` before fetching any URL: disallowed paths are skipped with a
metric and a log line, never silently. Sites that know better can opt out
with ``respect_robots: false``.

Failure policy (RFC 9309): 4xx on the robots.txt means no rules (allow all);
5xx, 401/403, or a network error means assume complete disallow until the
cache entry expires — a missing robots.txt must never justify hammering a
site the operator believes is protected.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser

import httpx

from spiderforge.http.client import DEFAULT_USER_AGENT

_ROBOTS_PATH = "/robots.txt"


@dataclass
class _CacheEntry:
    """One origin's rules. parser=None means no usable robots.txt."""

    parser: RobotFileParser | None
    # When no rules were usable: allow the URL (4xx) or deny it (fetch failure)?
    allow_without_rules: bool
    fetched_at: float


class RobotsCache:
    """Fetch and cache robots.txt per origin; answer allow/deny per URL."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        *,
        ttl_s: float = 3600.0,
        user_agent: str = DEFAULT_USER_AGENT,
    ) -> None:
        self._client = client
        self._ttl_s = ttl_s
        self._default_user_agent = user_agent
        self._entries: dict[str, _CacheEntry] = {}

    async def allowed(self, url: str, *, user_agent: str | None = None) -> bool:
        """True when the URL may be fetched under the site's robots.txt."""
        parsed = urlparse(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        entry = self._entries.get(origin)
        if entry is None or time.monotonic() - entry.fetched_at > self._ttl_s:
            entry = await self._load(origin)
            self._entries[origin] = entry
        if entry.parser is None:
            return entry.allow_without_rules
        agent = user_agent or self._default_user_agent
        return entry.parser.can_fetch(agent, url)

    async def _load(self, origin: str) -> _CacheEntry:
        try:
            response = await self._client.get(origin + _ROBOTS_PATH)
        except httpx.HTTPError:
            return _CacheEntry(parser=None, allow_without_rules=False, fetched_at=time.monotonic())
        if response.status_code in (401, 403) or response.status_code >= 500:
            # Access denied or server trouble: assume complete disallow.
            return _CacheEntry(parser=None, allow_without_rules=False, fetched_at=time.monotonic())
        if response.status_code >= 400:
            # 404/410/other 4xx: no robots.txt, so no rules.
            return _CacheEntry(parser=None, allow_without_rules=True, fetched_at=time.monotonic())
        parser = RobotFileParser()
        parser.set_url(origin + _ROBOTS_PATH)
        parser.parse(response.text.splitlines())
        return _CacheEntry(parser=parser, allow_without_rules=True, fetched_at=time.monotonic())
