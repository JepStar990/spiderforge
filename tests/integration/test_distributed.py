"""Distributed mode against real Redis: arq queue roundtrip + shared bucket."""

from __future__ import annotations

import asyncio

import pytest_asyncio
from redis.asyncio import Redis

from spiderforge.contracts.models import BucketConfig, CrawlJob
from spiderforge.http.ratelimit import RedisBucket
from spiderforge.queue.arq_backend import QUEUE_NAME, ArqQueue

REDIS_URL = "redis://localhost:6379/15"  # db 15: isolated from everything else


@pytest_asyncio.fixture(loop_scope="session")
async def redis() -> Redis[bytes]:
    client = Redis.from_url(REDIS_URL)
    await client.flushdb()
    yield client
    await client.flushdb()
    await client.aclose()


class TestArqQueue:
    async def test_put_enqueues_job(self, redis) -> None:
        queue = ArqQueue(REDIS_URL)
        try:
            job = CrawlJob(site_slug="dist-site", url="https://x.example.com/a")
            await queue.put(job)
            assert await queue.size() >= 1
            raw = await redis.zrange(QUEUE_NAME, 0, -1)
            assert raw is not None and len(raw) == 1
        finally:
            await queue.close()

    async def test_nack_requeues(self, redis) -> None:
        queue = ArqQueue(REDIS_URL)
        try:
            job = CrawlJob(site_slug="dist-site", url="https://x.example.com/a")
            await queue.nack(job, delay_s=0.0)  # immediate requeue
            # The re-arm defers into a background task (arq's finish path
            # zrems any same-id enqueue made inside the failing job) — give
            # it a tick to land.
            await asyncio.sleep(0.2)
            assert await queue.size() >= 1
        finally:
            await queue.close()

    async def test_get_and_ack_are_noops(self, redis) -> None:
        queue = ArqQueue(REDIS_URL)
        try:
            job = CrawlJob(site_slug="dist-site", url="https://x.example.com/a")
            assert await queue.get() is None
            await queue.ack(job)  # must not raise
        finally:
            await queue.close()


class TestRedisBucket:
    async def test_burst_then_throttle(self, redis) -> None:
        bucket = RedisBucket(
            redis, "test-domain.example.com", BucketConfig(rate=100.0, burst=3)
        )
        for _ in range(3):
            assert await bucket.wait() == 0.0
        assert await bucket.wait() > 0.0

    async def test_bucket_shared_across_instances(self, redis) -> None:
        """Two RedisBucket objects (like two workers) share ONE bucket."""
        a = RedisBucket(redis, "shared.example.com", BucketConfig(rate=1.0, burst=1))
        b = RedisBucket(redis, "shared.example.com", BucketConfig(rate=1.0, burst=1))
        assert await a.wait() == 0.0
        wait_b = await b.wait()  # b sees the token a consumed
        assert 0.9 < wait_b <= 1.01

    async def test_refills_over_time(self, redis) -> None:
        bucket = RedisBucket(redis, "refill.example.com", BucketConfig(rate=10.0, burst=3))
        for _ in range(3):
            assert await bucket.wait() == 0.0  # drain the burst
        await asyncio.sleep(0.25)  # 2.5 tokens accrued at 10/s (capped at burst=3)
        assert await bucket.wait() == 0.0
        assert await bucket.wait() == 0.0
        assert await bucket.wait() > 0.0  # only 2.5 refilled, 3rd waits

    async def test_redis_outage_falls_back_to_local(self) -> None:
        """Unreachable Redis: the bucket keeps serving politely (local)."""
        dead = Redis.from_url("redis://localhost:1", socket_connect_timeout=0.5)
        bucket = RedisBucket(dead, "outage.example.com", BucketConfig(rate=100.0, burst=2))
        assert await bucket.wait() == 0.0  # fallback token, no exception
        await dead.aclose()
