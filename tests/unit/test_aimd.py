"""AIMD concurrency limiter: additive increase, multiplicative decrease."""

from __future__ import annotations

import asyncio

from spiderforge.contracts.models import AimdConfig
from spiderforge.http import AimdLimiter


def cfg(**overrides: object) -> AimdConfig:
    base: dict[str, object] = {
        "initial_concurrency": 2,
        "max_concurrency": 6,
        "window_requests": 5,
        "error_ratio_threshold": 0.2,
        "latency_p99_ms": 1000.0,
        "additive_step": 1,
    }
    base.update(overrides)
    return AimdConfig.model_validate(base)


async def feed(limiter: AimdLimiter, outcomes: list[tuple[bool, float]]) -> None:
    for ok, latency in outcomes:
        await limiter.acquire()
        await limiter.release(ok, latency)


class TestAimd:
    async def test_clean_window_adds_capacity(self) -> None:
        limiter = AimdLimiter(cfg())
        assert limiter.capacity == 2
        await feed(limiter, [(True, 10.0)] * 5)
        assert limiter.capacity == 3
        await feed(limiter, [(True, 10.0)] * 5)
        assert limiter.capacity == 4

    async def test_error_ratio_halves_capacity(self) -> None:
        limiter = AimdLimiter(cfg())
        await feed(limiter, [(True, 10.0)] * 5)
        assert limiter.capacity == 3
        # 2 of 5 fail -> 0.4 > 0.2 threshold -> multiplicative decrease
        await feed(
            limiter,
            [(False, 10.0), (True, 10.0), (False, 10.0), (True, 10.0), (True, 10.0)],
        )
        assert limiter.capacity == 1

    async def test_high_p99_latency_halves_capacity(self) -> None:
        limiter = AimdLimiter(cfg())
        await feed(limiter, [(True, 10.0)] * 5)
        assert limiter.capacity == 3
        # one slow outlier drives p99 over the limit despite zero errors
        await feed(limiter, [(True, 10.0)] * 4 + [(True, 5000.0)])
        assert limiter.capacity == 1

    async def test_never_below_one(self) -> None:
        limiter = AimdLimiter(cfg(initial_concurrency=1))
        await feed(limiter, [(False, 10.0)] * 5)
        assert limiter.capacity == 1
        await feed(limiter, [(False, 10.0)] * 5)
        assert limiter.capacity == 1

    async def test_never_above_max(self) -> None:
        limiter = AimdLimiter(cfg())
        for _ in range(20):
            await feed(limiter, [(True, 10.0)] * 5)
        assert limiter.capacity == 6

    async def test_exact_threshold_does_not_decrease(self) -> None:
        limiter = AimdLimiter(cfg())
        await feed(limiter, [(True, 10.0)] * 5)
        assert limiter.capacity == 3
        # 1 of 5 fails -> 0.2, NOT > 0.2 -> additive increase
        await feed(limiter, [(False, 10.0)] + [(True, 10.0)] * 4)
        assert limiter.capacity == 4

    async def test_concurrency_is_enforced(self) -> None:
        limiter = AimdLimiter(cfg(max_concurrency=2))
        in_flight = 0
        peak = 0

        async def task() -> None:
            nonlocal in_flight, peak
            await limiter.acquire()
            in_flight += 1
            peak = max(peak, in_flight)
            await asyncio.sleep(0.05)
            in_flight -= 1
            await limiter.release(True, 10.0)

        await asyncio.gather(*[task() for _ in range(6)])
        assert peak <= 2
