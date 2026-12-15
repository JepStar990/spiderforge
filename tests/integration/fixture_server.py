"""Deterministic HTTP fixture server for integration tests.

Routes simulate every real-world outcome the pipeline must handle:
conditional requests (etag/304), content changes, transient 5xx, sustained
5xx, 429 with Retry-After, 404s, and slow responses. All state is mutable so
tests can flip server behaviour mid-test (e.g. "the site recovered").
"""

from __future__ import annotations

import asyncio
import hashlib
import time
from collections.abc import Callable

import aiohttp
from aiohttp import web

HTML = """<!DOCTYPE html>
<html><head><title>{title}</title>
<script type="application/ld+json">
{{"@context": "https://schema.org", "@graph": [
  {{"@type": "Article", "headline": "{title}", "datePublished": "2026-01-15",
   "author": {{"@type": "Person", "name": "Ada Lovelace"}}}}
]}}
</script></head>
<body><article data-id="{article_id}">
  <h1>{title}</h1>
  <span class="byline">Ada Lovelace</span>
  <time datetime="2026-01-15">Jan 15, 2026</time>
  <div class="content">{body}</div>
</article></body></html>
"""


class ProxyServer:
    """A minimal forwarding HTTP proxy — records every proxied request.

    Clients send absolute-form request targets ("GET http://host/path")
    when using an HTTP proxy; the proxy forwards them with a real client
    session and passes the response back. Counts hits so tests can prove
    a fetch really went through the proxy.
    """

    def __init__(self) -> None:
        self.app = web.Application()
        self.app.router.add_route("*", "/{tail:.*}", self._forward)
        self.hits = 0
        self._port: int | None = None
        self._runner: web.AppRunner | None = None
        self._session: aiohttp.ClientSession | None = None

    @property
    def url(self) -> str:
        assert self._port is not None, "proxy not started"
        return f"http://127.0.0.1:{self._port}"

    async def start(self) -> None:
        self._session = aiohttp.ClientSession()
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert self._runner.addresses is not None
        self._port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
        if self._session is not None:
            await self._session.close()

    async def _forward(self, request: web.Request) -> web.Response:
        self.hits += 1
        assert self._session is not None
        target = str(request.url)
        headers = {
            name: value
            for name, value in request.headers.items()
            if name.lower() not in ("host", "proxy-connection", "connection", "accept-encoding")
        }
        async with self._session.request(
            request.method, target, headers=headers, allow_redirects=False
        ) as response:
            body = await response.read()
            return web.Response(
                status=response.status,
                body=body,
                headers={
                    name: value
                    for name, value in response.headers.items()
                    if name.lower()
                    not in ("content-length", "transfer-encoding", "connection")
                },
            )


class FixtureServer:
    def __init__(self) -> None:
        self.app = web.Application()
        self.app.router.add_get("/page/hello", self._hello)
        self.app.router.add_get("/page/links", self._links)
        self.app.router.add_get("/page/mutable", self._mutable)
        self.app.router.add_get("/page/broken", self._broken)
        self.app.router.add_get("/page/js", self._js)
        self.app.router.add_get("/page/js-click", self._js_click)
        self.app.router.add_get("/page/js-late", self._js_late)
        self.app.router.add_get("/page/js-slow-late", self._js_slow_late)
        self.app.router.add_get("/page/js-scroll", self._js_scroll)
        self.app.router.add_get("/page/cookies", self._cookie_echo)
        self.app.router.add_get("/api/products/{product_id}", self._api_product)
        self.app.router.add_get("/page/auth-gated", self._auth_gated)
        self.app.router.add_get("/login", self._login_page)
        self.app.router.add_post("/login", self._login_submit)
        self.app.router.add_get("/errors/transient", self._transient)
        self.app.router.add_get("/errors/sustained", self._sustained)
        self.app.router.add_get("/rate-limited", self._rate_limited)
        self.app.router.add_get("/missing", self._missing)
        self.app.router.add_get("/slow", self._slow)
        self.app.router.add_get("/robots.txt", self._robots)
        self.app.router.add_get("/sitemap.xml", self._sitemap_index)
        self.app.router.add_get("/sitemap_products_1.xml", self._sitemap_products)
        self.app.router.add_get("/feed.xml", self._feed)
        self.app.router.add_get("/api/ontd/1/1", self._ontd)
        self.app.router.add_get("/api/ontd/partial", self._ontd_partial)
        self.app.router.add_get("/api/ontd/empty", self._ontd_empty)
        self.app.router.add_get("/api/gdelt", self._gdelt)

        self._port: int | None = None
        self._runner: web.AppRunner | None = None

        # Mutable per-test state
        self.mutable_counter = 0
        self.transient_failures_left = 0
        self.sustained_healthy = False
        self.robots_body = ""
        self.login_count = 0
        # Every completed response logs its path — tests assert that
        # feed-extract records never request the article pages.
        self.request_paths: list[str] = []
        self.app.on_response_prepare.append(self._log_path)

    # ------------------------------------------------------------ lifecycle

    @property
    def base_url(self) -> str:
        assert self._port is not None, "server not started"
        return f"http://127.0.0.1:{self._port}"

    async def start(self) -> None:
        self._runner = web.AppRunner(self.app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        assert self._runner.addresses is not None
        self._port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    def reset(self) -> None:
        self.mutable_counter = 0
        self.transient_failures_left = 0
        self.sustained_healthy = False
        self.robots_body = ""
        self.login_count = 0
        self.request_paths.clear()

    # ------------------------------------------------------------ routes

    def _page(self, request: web.Request, title: str, body: str, article_id: str) -> web.Response:
        content = HTML.format(title=title, body=body, article_id=article_id)
        etag = f'"{hashlib.sha256(content.encode()).hexdigest()}"'
        if request.headers.get("If-None-Match") == etag:
            return web.Response(status=304, headers={"ETag": etag})
        return web.Response(
            text=content,
            content_type="text/html",
            headers={"ETag": etag, "Last-Modified": "Wed, 15 Jan 2026 10:00:00 GMT"},
        )

    async def _hello(self, request: web.Request) -> web.Response:
        return self._page(request, "Hello World", "First article body.", "a-1")

    async def _links(self, request: web.Request) -> web.Response:
        html = (
            "<html><body>"
            '<a href="/page/hello">hello</a>'
            '<a href="/page/hello">duplicate</a>'
            '<a href="https://offsite.example.com/x">off-site</a>'
            '<a href="/missing">missing</a>'
            "</body></html>"
        )
        return web.Response(body=html, content_type="text/html")

    async def _broken(self, request: web.Request) -> web.Response:
        """A page whose redesign broke every selector in the old config."""
        from pathlib import Path

        html = (
            Path(__file__).resolve().parent.parent  # noqa: ASYNC240 - test fixture only
            / "fixtures"
            / "html"
            / "broken_page.html"
        ).read_bytes()
        return web.Response(body=html, content_type="text/html")

    async def _js(self, request: web.Request) -> web.Response:
        """Content exists only AFTER JavaScript runs — static fetch sees nothing."""
        return web.Response(
            text="""<!DOCTYPE html>
<html><head><title>JS Page</title></head>
<body>
  <div id="container"></div>
  <script>
    document.getElementById("container").innerHTML =
      '<article data-id="js-1"><h1>Rendered by JavaScript</h1>' +
      '<span class="byline">JS Author</span>' +
      '<time datetime="2026-02-01">Feb 1, 2026</time>' +
      '<div class="content">This content does not exist in the raw HTML.</div></article>';
  </script>
</body></html>""",
            content_type="text/html",
        )

    async def _js_click(self, request: web.Request) -> web.Response:
        """Content appears only after a click on the load-more button."""
        del request
        return web.Response(
            text="""<!DOCTYPE html>
<html><head><title>Click Page</title></head>
<body>
  <div id="container"></div>
  <button id="load-more">Load more</button>
  <script>
    document.getElementById("load-more").addEventListener("click", function () {
      document.getElementById("container").innerHTML =
        '<article data-id="js-2"><h1>Loaded by Click</h1></article>';
    });
  </script>
</body></html>""",
            content_type="text/html",
        )

    async def _js_late(self, request: web.Request) -> web.Response:
        """Content appears on its own after a delay — settle territory."""
        del request
        return web.Response(
            text="""<!DOCTYPE html>
<html><head><title>Late Page</title></head>
<body>
  <div id="container"></div>
  <script>
    setTimeout(function () {
      document.getElementById("container").innerHTML =
        '<article data-id="js-3"><h1>Arrived Late</h1></article>';
    }, 500);
  </script>
</body></html>""",
            content_type="text/html",
        )

    async def _js_slow_late(self, request: web.Request) -> web.Response:
        """Content arrives past the 10s settle cap — wait_for territory."""
        del request
        return web.Response(
            text="""<!DOCTYPE html>
<html><head><title>Slow Late Page</title></head>
<body>
  <div id="container"></div>
  <script>
    setTimeout(function () {
      document.getElementById("container").innerHTML =
        '<article data-id="js-9"><h1>Arrived Very Late</h1></article>';
    }, 12000);
  </script>
</body></html>""",
            content_type="text/html",
        )

    async def _js_scroll(self, request: web.Request) -> web.Response:
        """Lazy content that only loads when the page scrolls to the bottom."""
        del request
        return web.Response(
            text="""<!DOCTYPE html>
<html><head><title>Scroll Page</title></head>
<body>
  <div style="height: 2400px">tall spacer</div>
  <div id="extra"></div>
  <script>
    window.addEventListener("scroll", function () {
      if (window.innerHeight + window.scrollY >= document.body.scrollHeight - 20) {
        document.getElementById("extra").innerHTML =
          '<h1>Scrolled into View</h1>';
      }
    });
  </script>
</body></html>""",
            content_type="text/html",
        )

    async def _api_product(self, request: web.Request) -> web.Response:
        """The takealot-class pattern: the page is a shell, the data lives
        behind a JSON endpoint keyed by the product id."""
        product_id = request.match_info["product_id"]
        return web.json_response(
            {
                "product": {
                    "id": product_id,
                    "name": f"API Product {product_id}",
                    "price": {"amount": "1299.00", "currency": "ZAR"},
                    "image": "https://cdn.example.com/img.png",
                }
            }
        )

    async def _cookie_echo(self, request: web.Request) -> web.Response:
        """Echoes the Cookie header so auth-cookie tests can assert on it."""
        return web.Response(text=f"cookie:{request.headers.get('Cookie', '')}")

    async def _auth_gated(self, request: web.Request) -> web.Response:
        if "session=letmein" not in (request.headers.get("Cookie") or ""):
            return web.Response(status=403, text="login required")
        return self._page(request, "Members Only", "Gated content.", "a-5")

    async def _login_page(self, request: web.Request) -> web.Response:
        del request
        return web.Response(
            text="""<!DOCTYPE html>
<html><body>
  <form method="post" action="/login">
    <input id="username" name="username">
    <input id="password" name="password" type="password">
    <button id="submit" type="submit">Sign in</button>
  </form>
</body></html>""",
            content_type="text/html",
        )

    async def _login_submit(self, request: web.Request) -> web.Response:
        self.login_count += 1
        data = await request.post()
        if data.get("username") == "tester" and data.get("password") == "correct-horse":
            # aiohttp wants HTTP exceptions raised, not returned; the
            # exception object carries the redirect response + cookie.
            redirect = web.HTTPFound(location="/page/auth-gated")
            redirect.set_cookie("session", "letmein")
            raise redirect
        return web.Response(status=401, text="bad credentials")

    async def _mutable(self, request: web.Request) -> web.Response:
        self.mutable_counter += 1
        return self._page(
            request, f"Mutable #{self.mutable_counter}", "Changing body.", "a-2"
        )

    async def _transient(self, request: web.Request) -> web.Response:
        if self.transient_failures_left > 0:
            self.transient_failures_left -= 1
            return web.Response(status=500, text="boom")
        return self._page(request, "Recovered", "All good now.", "a-3")

    async def _sustained(self, request: web.Request) -> web.Response:
        if self.sustained_healthy:
            return self._page(request, "Healthy again", "Fixed.", "a-4")
        return web.Response(status=503, text="down for maintenance")

    async def _rate_limited(self, request: web.Request) -> web.Response:
        return web.Response(
            status=429, text="slow down", headers={"Retry-After": "2"}
        )

    async def _missing(self, request: web.Request) -> web.Response:
        return web.Response(status=404, text="not found")

    async def _robots(self, request: web.Request) -> web.Response:
        if not self.robots_body:
            return web.Response(status=404, text="not found")
        return web.Response(text=self.robots_body, content_type="text/plain")

    async def _sitemap_index(self, request: web.Request) -> web.Response:
        base = f"http://{request.host}"
        return web.Response(
            text=f"""<?xml version="1.0"?>
<urlset><sitemapindex>
<loc>{base}/sitemap_products_1.xml</loc>
</sitemapindex></urlset>""",
            content_type="application/xml",
        )

    async def _sitemap_products(self, request: web.Request) -> web.Response:
        base = f"http://{request.host}"
        return web.Response(
            text=f"""<?xml version="1.0"?>
<urlset>
<loc>{base}/page/hello</loc>
<loc>{base}/page/mutable</loc>
</urlset>""",
            content_type="application/xml",
        )

    async def _feed(self, request: web.Request) -> web.Response:
        """RSS 2.0 with on-site articles, an off-site link, and one
        tracking-param+fragment variant that ingestion must normalize."""
        base = f"http://{request.host}"
        return web.Response(
            text=f"""<?xml version="1.0"?>
<rss version="2.0"><channel>
<title>Fixture News</title>
<item><title>Hello</title><link>{base}/page/hello</link>
<pubDate>Wed, 10 Dec 2026 10:00:00 +0200</pubDate>
<description>Summary for hello</description>
<author>Feed Author</author>
<guid>hello-1</guid></item>
<item><title>Mutable</title><link>{base}/page/mutable</link>
<pubDate>Thu, 11 Dec 2026 10:00:00 +0200</pubDate>
<description>Summary for mutable</description></item>
<item><title>Offsite</title><link>https://offsite.example.com/x</link></item>
<item><title>Tracked</title><link>{base}/page/hello?utm_campaign=test#top</link></item>
</channel></rss>""",
            content_type="application/xml",
        )

    async def _gdelt(self, request: web.Request) -> web.Response:
        """GDELT DOC API artlist shape: external article URLs that
        metadata-extract jobs must NEVER request."""
        return web.json_response(
            {
                "articles": [
                    {
                        "url": "https://news.example.com/articles/hello",
                        "url_mobile": "",
                        "title": "Hello",
                        "seendate": "20261214T174500Z",
                        "socialimage": "https://news.example.com/img.jpg",
                        "domain": "news.example.com",
                        "language": "English",
                        "sourcecountry": "United Kingdom",
                    }
                ]
            }
        )

    async def _log_path(self, request: web.Request, response: web.Response) -> None:
        self.request_paths.append(request.path)

    async def _ontd(self, request: web.Request) -> web.Response:
        """A Wikipedia on-this-day shaped response: events with year (one
        negative BC year), text, and an optional pages list."""
        return web.json_response(
            {
                "events": [
                    {
                        "year": 1901,
                        "text": "Event one happened",
                        "pages": [{"title": "Page One"}],
                    },
                    {"year": -44, "text": "Event two happened", "pages": []},
                ]
            }
        )

    async def _ontd_partial(self, request: web.Request) -> web.Response:
        """A day where one event lacks its year — partial_batches sites
        store the complete events and quarantine the incomplete one."""
        return web.json_response(
            {
                "events": [
                    {
                        "year": 1901,
                        "text": "Event one happened",
                        "pages": [{"title": "Page One"}],
                    },
                    {"year": -44, "text": "Event two happened", "pages": []},
                    {"text": "Event three has no year", "pages": []},
                ]
            }
        )

    async def _ontd_empty(self, request: web.Request) -> web.Response:
        """Days with no curated events return an empty list."""
        return web.json_response({"events": []})

    async def _slow(self, request: web.Request) -> web.Response:
        await asyncio.sleep(2.0)
        return web.Response(text="finally")

    # ------------------------------------------------------------ probes

    async def wait_until(self, predicate: Callable[[], bool], deadline_s: float = 5.0) -> None:
        """Poll until predicate() is truthy (integration helper)."""
        deadline = time.monotonic() + deadline_s
        while time.monotonic() < deadline:
            if predicate():
                return
            await asyncio.sleep(0.05)
        raise AssertionError("condition not met within timeout")
