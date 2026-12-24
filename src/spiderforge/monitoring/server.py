"""Prometheus /metrics endpoint embedded in the worker process."""

from __future__ import annotations

from aiohttp import web
from prometheus_client import generate_latest

# prometheus_client's CONTENT_TYPE_LATEST is "text/plain; version=0.0.4;
# charset=utf-8" — aiohttp rejects a charset inside content_type and wants it
# as a separate argument (issue #81). Splitting produces the same header.
CONTENT_TYPE = "text/plain; version=0.0.4"


async def _metrics_handler(_: web.Request) -> web.Response:
    return web.Response(
        body=generate_latest(), content_type=CONTENT_TYPE, charset="utf-8"
    )


async def _healthz_handler(_: web.Request) -> web.Response:
    return web.Response(text="ok")


def build_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/metrics", _metrics_handler)
    app.router.add_get("/healthz", _healthz_handler)
    return app


async def start_metrics_server(
    port: int = 8001, host: str = "0.0.0.0"
) -> web.AppRunner:
    """Start the metrics server; returns the runner (shutdown = runner.cleanup()).

    The host is configurable (SPIDERFORGE_METRICS_HOST) — worker machines
    bind their LAN address so only the control node's scraper can pull
    (issue #79).
    """
    runner = web.AppRunner(build_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    return runner
