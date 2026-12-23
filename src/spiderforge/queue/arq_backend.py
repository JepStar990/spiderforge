"""Distributed queue backend — Redis + arq.

The in-process worker remains the default; when queue_backend=arq every
worker process pulls jobs from a shared Redis queue. arq's own retry
mechanism is DISABLED (max_tries=1): our retry policy owns retries — a
429/5xx/timeout retries in-job, a nack re-enqueues with an explicit delay.
Jobs are plain JSON (CrawlJob.model_dump) so any worker version can read them.

Dedupe and ownership (issue #79): job ids are deterministic — sha256 of the
canonical (site, url, kind) triple. arq 0.28's enqueue_job is already atomic
(WATCH on the job key + EXISTS job/result key + MULTI zadd), so a
deterministic id makes duplicate enqueues — including simultaneous ones and
enqueues while the job is running — structurally impossible. Completion
deletes the job key (legitimate refresh re-enqueues fine); failure writes a
result key, so nack clears the result key before re-arming — the ownership
aware re-arm that never touches another worker's in-progress key.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import datetime
from time import time
from typing import Any, cast

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from arq.constants import in_progress_key_prefix, result_key_prefix
from arq.worker import Function, Worker

from spiderforge.contracts.models import CrawlJob
from spiderforge.monitoring import logging as slog

log = slog.get_logger("queue.arq")

QUEUE_NAME = "arq:crawl"
BROWSER_QUEUE_NAME = "arq:crawl:browser"

CrawlFunction = Callable[[CrawlJob], Awaitable[None]]


def job_id_for(job: CrawlJob) -> str:
    """Deterministic 128-bit job id: the identity contract is an explicit
    canonical JSON object, not a string concatenation."""
    canonical = json.dumps(
        {"site": job.site_slug, "url": job.url, "kind": job.kind},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode()).hexdigest()[:32]


class ArqQueue:
    """Implements ports.QueueBackend for distributed mode.

    put/nack enqueue; get/ack are no-ops because the arq Worker owns job
    delivery in this mode.
    """

    def __init__(
        self,
        redis_url: str,
        queue_name: str = QUEUE_NAME,
        *,
        browser_queue_name: str = BROWSER_QUEUE_NAME,
        expire_days: int = 7,
    ) -> None:
        self._redis_url = redis_url
        self._queue_name = queue_name
        self._browser_queue_name = browser_queue_name
        self._expire_s = expire_days * 86400
        self._pool: ArqRedis | None = None
        self._background: set[asyncio.Task[None]] = set()

    async def _get_pool(self) -> ArqRedis:
        if self._pool is None:
            self._pool = await create_pool(RedisSettings.from_dsn(self._redis_url))
        return self._pool

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None:
        pool = await self._get_pool()
        queue_name = self._browser_queue_name if browser else self._queue_name
        await pool.enqueue_job(
            "crawl",
            job.model_dump(mode="json"),
            _job_id=job_id_for(job),
            _queue_name=queue_name,
            _expires=self._expire_s,
        )

    async def get(self) -> CrawlJob | None:
        return None  # arq Worker delivers jobs, not this queue

    async def ack(self, job: CrawlJob) -> None:
        del job  # arq acks automatically when the task returns

    async def nack(self, job: CrawlJob, delay_s: float) -> None:
        """Requeue after delay_s — deferred into a background task, matching
        MemoryQueue semantics.

        Ordering matters (this is called from INSIDE the failing job): arq
        finishes the job only after the crawl function returns, and its
        finish path zrem's the job id from the queue — an immediate
        re-enqueue here would be silently deleted. The background task runs
        after the delay, by which time our run is terminal: it clears the
        failure result key (the ownership-aware re-arm — the result key is
        ours once written) and re-enqueues the SAME deterministic id. If the
        id is somehow still in-progress (an overlapping rogue re-arm), it
        skips rather than create a second live copy of a running job.
        """
        pool = await self._get_pool()
        job_id = job_id_for(job)

        async def _requeue() -> None:
            await asyncio.sleep(delay_s)
            # Our own run's finish path (finish_failed_job) deletes the
            # in-progress key AFTER this function returns — the exact order
            # of this wakeup against that cleanup is not deterministic. Give
            # our own finish a short window to land; if the id is STILL
            # in-progress after that, another worker genuinely owns it and
            # the re-arm is skipped (never create a second live copy).
            for _ in range(25):
                if not await pool.exists(in_progress_key_prefix + job_id):
                    break
                await asyncio.sleep(0.2)
            else:
                log.warning("nack_skipped_in_progress", site=job.site_slug, url=job.url)
                return
            await pool.delete(result_key_prefix + job_id)
            await pool.enqueue_job(
                "crawl",
                job.model_dump(mode="json"),
                _job_id=job_id,
                _queue_name=self._queue_name,
                _expires=self._expire_s,
            )
            log.info("job_requeued", site=job.site_slug, url=job.url, delay_s=delay_s)

        task = asyncio.create_task(_requeue())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def size(self) -> int:
        pool = await self._get_pool()
        # arq stores its queue as a sorted set (job ids scored by defer time).
        return int(await pool.zcard(self._queue_name))

    async def oldest_job_age(self) -> float | None:
        pool = await self._get_pool()
        oldest = await pool.zrange(self._queue_name, start=0, end=0, withscores=True)
        if not oldest:
            return None
        # arq scores are unix milliseconds.
        return max(0.0, time() - float(oldest[0][1]) / 1000.0)

    async def close(self) -> None:
        for task in list(self._background):
            task.cancel()
        self._background.clear()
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
        # FLOOR at 2 — pinned empirically: with max_jobs=1 the slot
        # bookkeeping drops the re-claim of a re-enqueued (nack'd) job id,
        # so retries would silently never execute on a 1-concurrency worker.
        max_jobs=max(2, concurrency),
        # No result retention: spiderforge never reads arq results, and a
        # retained result key would suppress legitimate re-crawls of a
        # completed URL for keep_result_s (the enqueue dedupe checks it).
        keep_result=0,
    )
