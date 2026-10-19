"""Retry policy — retry ONLY on 429/500/502/503/timeouts. Never blindly.

- 404/403/other 4xx: permanent, never retried.
- Validation failures: handled by the quarantine path, never retried.
- Retry-After is always honoured (integer-seconds and HTTP-date forms).
- Backoff is exponential with jitter, capped, never hammering.
"""

from __future__ import annotations

import random
from datetime import UTC
from email.utils import parsedate_to_datetime

from spiderforge.contracts.errors import FetchError, RetryableFetchError
from spiderforge.contracts.models import RetryConfig

_RETRYABLE_STATUSES = {429, 500, 502, 503}


def is_retryable_status(status: int | None) -> bool:
    return status in _RETRYABLE_STATUSES


def parse_retry_after(value: str | None) -> float | None:
    """Parse Retry-After: integer seconds or HTTP-date. None if absent/invalid."""
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        dt = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:  # pragma: no cover - defensive
        return None
    from datetime import datetime

    return max(0.0, (dt - datetime.now(UTC)).total_seconds())


class RetryPolicy:
    """Decides retryability and computes the next attempt delay."""

    def __init__(self, cfg: RetryConfig, rng: random.Random | None = None) -> None:
        self.cfg = cfg
        self._rng: random.Random = rng if rng is not None else random.Random()

    def is_retryable(self, exc: BaseException) -> bool:
        """Only RetryableFetchError is ever retried — nothing else."""
        return isinstance(exc, RetryableFetchError)

    def delay_for(self, attempt: int, retry_after: float | None = None) -> float:
        """Delay before attempt ``attempt`` (0-based) retries.

        Exponential base with full jitter (0.5x to 1.5x), capped; Retry-After
        always wins when the server asked us to wait longer.
        """
        # 1 << attempt == 2**attempt for non-negative ints; bit shift sidesteps
        # a mypy 2.4 pow-typing regression (2**attempt infers as Any).
        base = min(self.cfg.max_delay_s, self.cfg.base_delay_s * (1 << attempt))
        delay = base * self._rng.uniform(0.5, 1.5)
        if retry_after is not None and retry_after > 0:
            delay = max(delay, retry_after + self._rng.uniform(0.0, 1.0))
        return delay

    @staticmethod
    def classify_fetch_error(exc: FetchError) -> str:
        """Metric label for a fetch failure."""
        from spiderforge.contracts.errors import (
            FetchTimeoutError,
            NetworkError,
            PermanentFetchError,
        )

        if isinstance(exc, FetchTimeoutError):
            return "timeout"
        if isinstance(exc, NetworkError):
            return "network"
        if isinstance(exc, PermanentFetchError):
            return "permanent"
        return "retryable_exhausted"
