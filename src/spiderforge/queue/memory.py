"""In-process queue — the default single-worker backend. Zero infrastructure.

Dedupe: a (site, url) is queued at most once until it reaches a terminal
state (acked or dead). nack re-enqueues after the given delay.
"""

from __future__ import annotations

import asyncio

from spiderforge.contracts.models import CrawlJob


class MemoryQueue:
    def __init__(self) -> None:
        self._queue: asyncio.Queue[CrawlJob] = asyncio.Queue()
        self._inflight: set[tuple[str, str]] = set()
        self._background: set[asyncio.Task[None]] = set()

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None:
        del browser  # single-process mode has no queue routing
        key = (job.site_slug, job.url)
        if key in self._inflight:
            return
        self._inflight.add(key)
        await self._queue.put(job)

    async def get(self) -> CrawlJob | None:
        # Cancellation MUST propagate: swallowing it here turns worker loops
        # into zombies that never terminate and hang event-loop shutdown.
        return await self._queue.get()

    async def ack(self, job: CrawlJob) -> None:
        self._inflight.discard((job.site_slug, job.url))

    async def nack(self, job: CrawlJob, delay_s: float) -> None:
        """Requeue after delay_s (backoff is the caller's decision)."""
        self._inflight.discard((job.site_slug, job.url))

        async def _requeue() -> None:
            await asyncio.sleep(delay_s)
            await self.put(job)

        task = asyncio.create_task(_requeue())
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    async def size(self) -> int:
        return self._queue.qsize()

    async def oldest_job_age(self) -> float | None:
        # The in-process queue does not stamp enqueue times.
        return None
