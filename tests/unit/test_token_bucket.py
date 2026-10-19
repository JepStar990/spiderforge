"""Token bucket math — deterministic via an injected fake clock."""

from __future__ import annotations

import pytest

from spiderforge.contracts.errors import RateLimitError
from spiderforge.http import TokenBucket


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


class TestTokenBucket:
    def test_burst_allows_immediate_acquisitions(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(rate=2.0, burst=4, clock=clock)
        for _ in range(4):
            assert bucket.wait_for_token() == 0.0

    def test_wait_after_burst_exhausted(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(rate=2.0, burst=4, clock=clock)
        for _ in range(4):
            bucket.wait_for_token()
        # 1 token per 0.5s at rate 2/s
        assert bucket.wait_for_token() == pytest.approx(0.5)

    def test_wait_elapses_then_token_available(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(rate=2.0, burst=4, clock=clock)
        for _ in range(4):
            bucket.wait_for_token()
        assert bucket.wait_for_token() == pytest.approx(0.5)
        clock.advance(0.5)
        assert bucket.wait_for_token() == 0.0

    def test_refill_capped_at_burst(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(rate=2.0, burst=4, clock=clock)
        for _ in range(4):
            bucket.wait_for_token()
        clock.advance(100.0)  # long idle: tokens must cap at burst, not accumulate
        acquired = 0
        for _ in range(4):
            assert bucket.wait_for_token() == 0.0
            acquired += 1
        assert acquired == 4  # exactly burst, nothing more
        assert bucket.wait_for_token() > 0.0

    def test_invalid_configuration_rejected(self) -> None:
        with pytest.raises(RateLimitError):
            TokenBucket(rate=0.0, burst=1)
        with pytest.raises(RateLimitError):
            TokenBucket(rate=1.0, burst=0)

    def test_partial_refill_fractional_tokens(self) -> None:
        clock = FakeClock()
        bucket = TokenBucket(rate=1.0, burst=1, clock=clock)
        assert bucket.wait_for_token() == 0.0
        clock.advance(0.25)  # 0.25 tokens accrued
        assert bucket.wait_for_token() == pytest.approx(0.75)
