"""Distributed queue backend — Redis + arq.

The in-process worker remains the default; when queue_backend=arq every
worker process pulls jobs from a shared Redis queue. arq's own retry
mechanism is DISABLED (max_tries=1): our retry policy owns retries — a
429/5xx/timeout retries in-job, a nack re-enqueues with an explicit delay.
Jobs are plain JSON (CrawlJob.model_dump) so any worker version can read them.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, cast

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.worker import Function, Worker

from spiderforge.contracts.models import CrawlJob
from spiderforge.monitoring import logging as slog

log = slog.get_logger("queue.arq")

QUEUE_NAME = "arq:crawl"

CrawlFunction = Callable[[CrawlJob], Awaitable[None]]


class ArqQueue:
    """Implements ports.QueueBackend for distributed mode.

    put/nack enqueue; get/ack are no-ops because the arq Worker owns job
    delivery in this mode.
    """

    def __init__(self, redis_url: str, queue_name: str = QUEUE_NAME) -> None:
        self._redis_url = redis_url
        self._queue_name = queue_name
        self._pool: ArqRedis | None = None

    async def _get_pool(self) -> ArqRedis:
        if self._pool is None:
            self._pool = await create_pool(RedisSettings.from_dsn(self._redis_url))
        return self._pool

    async def put(self, job: CrawlJob) -> None:
        pool = await self._get_pool()
        await pool.enqueue_job(
            "crawl", job.model_dump(mode="json"), _queue_name=self._queue_name
        )

    async def get(self) -> CrawlJob | None:
        return None  # arq Worker delivers jobs, not this queue

    async def ack(self, job: CrawlJob) -> None:
        del job  # arq acks automatically when the task returns

    async def nack(self, job: CrawlJob, delay_s: float) -> None:
        pool = await self._get_pool()
        await pool.enqueue_job(
            "crawl",
            job.model_dump(mode="json"),
            _queue_name=self._queue_name,
            _defer_by=delay_s,
        )
        log.info("job_requeued", site=job.site_slug, url=job.url, delay_s=delay_s)

    async def size(self) -> int:
        pool = await self._get_pool()
        # arq stores its queue as a sorted set (job ids scored by defer time).
        return int(await pool.zcard(self._queue_name))

    async def close(self) -> None:
        if self._pool is not None:
            await self._pool.aclose()  # type: ignore[attr-defined]  # arq stub lags runtime
            self._pool = None


def make_crawl_function(
    process: CrawlFunction,
) -> Callable[[dict[str, Any], dict[str, Any]], Awaitable[None]]:
    """The arq task: decode the JSON job and run the worker state machine."""

    async def crawl(_ctx: dict[str, Any], job_dict: dict[str, Any]) -> None:
        raw = dict(job_dict)
        # arq's JSON serializer stringifies datetimes; the strict contract
        # requires real datetime objects, so coerce at the boundary.
        if isinstance(raw.get("enqueued_at"), str):
            raw["enqueued_at"] = datetime.fromisoformat(
                raw["enqueued_at"].replace("Z", "+00:00")
            )
        job = CrawlJob.model_validate(raw)
        await process(job)

    # arq looks jobs up by the function's __qualname__ — a closure's qualname
    # carries "<locals>", so pin it to the name jobs are enqueued under.
    crawl.__name__ = "crawl"
    crawl.__qualname__ = "crawl"
    return crawl


def build_arq_worker(
    redis_url: str,
    crawl_function: Callable[[dict[str, Any], dict[str, Any]], Awaitable[None]],
    *,
    concurrency: int,
    queue_name: str = QUEUE_NAME,
) -> Worker:
    """arq Worker with max_tries=1 — our retry policy owns retries."""
    return Worker(
        functions=[cast(Function, crawl_function)],
        redis_settings=RedisSettings.from_dsn(redis_url),
        max_tries=1,
        queue_name=queue_name,
        retry_jobs=False,
        job_timeout=300,
        # arq 0.28: per-worker concurrency is max_jobs (jobs in flight).
        max_jobs=concurrency,
    )
