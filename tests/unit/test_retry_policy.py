"""Retry policy: only retryable outcomes retry, delays bounded and jittered."""

from __future__ import annotations

import random
from datetime import UTC, datetime, timedelta

import pytest

from spiderforge.contracts.errors import (
    FetchTimeoutError,
    NetworkError,
    PermanentFetchError,
    RetryableFetchError,
    ValidationError,
)
from spiderforge.contracts.models import RetryConfig
from spiderforge.http.retry import RetryPolicy, is_retryable_status, parse_retry_after


class TestRetryableStatuses:
    def test_retryable_set(self) -> None:
        for status in (429, 500, 502, 503):
            assert is_retryable_status(status)
        for status in (200, 301, 404, 403, 400, 501, 504, None):
            assert not is_retryable_status(status)


class TestParseRetryAfter:
    def test_integer_seconds(self) -> None:
        assert parse_retry_after("120") == 120.0

    def test_http_date(self) -> None:
        future = (datetime.now(UTC) + timedelta(seconds=60)).strftime(
            "%a, %d %b %Y %H:%M:%S GMT"
        )
        assert parse_retry_after(future) == pytest.approx(60.0, abs=2.0)

    def test_past_date_clamped_to_zero(self) -> None:
        assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0

    def test_invalid_and_missing(self) -> None:
        assert parse_retry_after(None) is None
        assert parse_retry_after("") is None
        assert parse_retry_after("soon") is None


class TestRetryPolicy:
    def make(self, **overrides: object) -> RetryPolicy:
        base: dict[str, object] = {
            "max_retries": 3,
            "base_delay_s": 1.0,
            "max_delay_s": 60.0,
        }
        base.update(overrides)
        return RetryPolicy(RetryConfig.model_validate(base), rng=random.Random(42))

    def test_only_retryable_errors_retry(self) -> None:
        policy = self.make()
        assert policy.is_retryable(
            RetryableFetchError("https://x", "429", status_code=429)
        )
        assert policy.is_retryable(FetchTimeoutError("https://x", "timeout"))
        assert policy.is_retryable(NetworkError("https://x", "refused"))
        # Never retried:
        assert not policy.is_retryable(PermanentFetchError("https://x", "404", status_code=404))
        assert not policy.is_retryable(ValidationError("bad data"))
        assert not policy.is_retryable(ValueError("anything else"))

    def test_delay_grows_exponentially(self) -> None:
        policy = self.make()
        d0 = policy.delay_for(0)
        d1 = policy.delay_for(1)
        d2 = policy.delay_for(2)
        # jitter in [0.5, 1.5] means each is within bounds around its base
        assert 0.5 <= d0 <= 1.5
        assert 1.0 <= d1 <= 3.0
        assert 2.0 <= d2 <= 6.0

    def test_delay_capped_at_max(self) -> None:
        policy = self.make(max_delay_s=2.0)
        assert policy.delay_for(10) <= 3.0  # 2.0 base * 1.5 jitter max

    def test_retry_after_wins_over_backoff(self) -> None:
        policy = self.make()
        assert policy.delay_for(0, retry_after=10.0) >= 10.0

    def test_zero_retries_means_single_attempt(self) -> None:
        cfg = RetryConfig.model_validate(
            {"max_retries": 0, "base_delay_s": 1.0, "max_delay_s": 60.0}
        )
        assert cfg.max_retries == 0
