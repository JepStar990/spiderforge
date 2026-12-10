"""HTTP client factory — the transport seam.

Direct connections are the default. Proxied fetches use one client per
proxy URL (httpx proxies are per-client), shared by every site that
declares that proxy — see ADR 0004.
"""

from __future__ import annotations

import httpx

DEFAULT_USER_AGENT = "SpiderforgeBot/0.1 (+https://github.com/JepStar990; polite scraper)"


def build_client(
    *,
    user_agent: str = DEFAULT_USER_AGENT,
    max_connections: int = 50,
    max_keepalive: int = 20,
    timeout_s: float = 30.0,
    proxy: str | None = None,
) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        http2=True,
        follow_redirects=True,
        headers={"User-Agent": user_agent, "Accept": "text/html,*/*;q=0.9"},
        limits=httpx.Limits(
            max_connections=max_connections,
            max_keepalive_connections=max_keepalive,
        ),
        timeout=httpx.Timeout(
            connect=min(10.0, timeout_s), read=timeout_s, write=timeout_s, pool=10.0
        ),
        proxy=proxy,
    )
