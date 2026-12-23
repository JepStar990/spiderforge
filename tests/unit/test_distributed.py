

def test_worker_concurrency_floored_at_two() -> None:
    """Pinned arq 0.28 edge: max_jobs=1 drops the re-claim of a nack'd job
    id, so retries silently never execute. The floor is a correctness
    guarantee, not a tuning choice (issue #79)."""
    from spiderforge.queue.arq_backend import build_arq_worker

    async def _fn(ctx: dict, raw: dict) -> None: ...

    worker = build_arq_worker(
        "redis://localhost:6379/15", _fn, concurrency=1
    )
    assert worker.max_jobs == 2
    worker = build_arq_worker(
        "redis://localhost:6379/15", _fn, concurrency=8
    )
    assert worker.max_jobs == 8
