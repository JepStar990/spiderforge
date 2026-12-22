"""Hard-kill crash worker for the empirical recovery test (issue #79).

Runs as a SUBPROCESS so the test can SIGKILL it mid-job — a graceful
asyncio cancel would let arq's finish path clean up, which is NOT the crash
the recovery property must cover. Writes a marker file when the job starts,
then hangs until killed.

Usage: python arq_crash_worker.py <redis-url> <url> <marker-path>
"""

from __future__ import annotations

import asyncio
import sys

from arq.connections import RedisSettings
from arq.worker import Worker


async def main() -> None:
    redis_url, url, marker_path = sys.argv[1], sys.argv[2], sys.argv[3]

    def _mark() -> None:
        with open(marker_path, "w") as handle:
            handle.write("started")

    async def crawl(ctx: dict, raw: dict) -> None:
        await asyncio.to_thread(_mark)
        await asyncio.Event().wait()  # hang until SIGKILL

    crawl.__name__ = "crawl"
    crawl.__qualname__ = "crawl"

    worker = Worker(
        functions=[crawl],
        redis_settings=RedisSettings.from_dsn(redis_url),
        max_tries=1,
        retry_jobs=False,
        queue_name="arq:crawl",
        job_timeout=60,
        max_jobs=1,
        keep_result=0,
    )
    # Enqueue with the SAME deterministic id the parent expects — the parent
    # shrinks exactly this job's in-progress TTL after the SIGKILL.
    from datetime import UTC, datetime

    from arq import create_pool

    from spiderforge.contracts.models import CrawlJob
    from spiderforge.queue.arq_backend import job_id_for

    pool = await create_pool(RedisSettings.from_dsn(redis_url))
    await pool.enqueue_job(
        "crawl",
        {
            "site_slug": "crash-site",
            "url": url,
            "kind": "refresh",
            "enqueued_at": "2026-12-22T00:00:00Z",
        },
        _queue_name="arq:crawl",
        _job_id=job_id_for(
            CrawlJob(
                site_slug="crash-site",
                url=url,
                kind="refresh",
                enqueued_at=datetime.now(UTC),
            )
        ),
    )
    await pool.aclose()  # type: ignore[attr-defined]
    await worker.async_run()


if __name__ == "__main__":
    asyncio.run(main())
