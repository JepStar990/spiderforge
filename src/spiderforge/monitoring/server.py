"""Prometheus /metrics endpoint embedded in the worker process."""

from __future__ import annotations

from aiohttp import web
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest


async def _metrics_handler(_: web.Request) -> web.Response:
    return web.Response(body=generate_latest(), content_type=CONTENT_TYPE_LATEST)


async def _healthz_handler(_: web.Request) -> web.Response:
    return web.Response(text="ok")


async def start_metrics_server(port: int = 8001) -> web.AppRunner:
    """Start the metrics server; returns the runner (shutdown = runner.cleanup())."""
    app = web.Application()
    app.router.add_get("/metrics", _metrics_handler)
    app.router.add_get("/healthz", _healthz_handler)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", port)
    await site.start()
    return runner
