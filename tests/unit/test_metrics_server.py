"""Metrics/healthz endpoints serve without a real socket (issue #81)."""

from __future__ import annotations

from aiohttp.test_utils import TestClient, TestServer

from spiderforge.monitoring.server import build_app


async def test_metrics_endpoint_serves_prometheus_text() -> None:
    client = TestClient(TestServer(build_app()))
    async with client:
        response = await client.get("/metrics")
        assert response.status == 200
        assert response.headers["Content-Type"].startswith("text/plain; version=0.0.4")
        body = await response.text()
        assert "spiderforge_records_stored_total" in body


async def test_healthz_endpoint_ok() -> None:
    client = TestClient(TestServer(build_app()))
    async with client:
        response = await client.get("/healthz")
        assert response.status == 200
        assert await response.text() == "ok"
