"""Intelligent rate limiting — the politeness core of the scraper.

Three cooperating mechanisms per domain:

1. TokenBucket — hard sustained-rate cap with burst allowance. The clock is
   injected so every piece of math is unit-testable with a fake clock.
2. AimdLimiter — adaptive concurrency (Netflix concurrency-limits style):
   additive increase / multiplicative decrease driven by observed error
   ratio and p99 latency. Never below 1 so a domain can always probe.
3. CircuitBreaker — fail-fast on sustained target breakage. 429 never
   breaks the circuit: it signals rate limiting, not breakage.

DomainLimiter composes them behind the ports.RateLimiter seam. A Redis-
coordinated bucket (distributed mode) plugs in via the same seam in Phase 5.
"""

from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum

from spiderforge.contracts.errors import CircuitOpenError, RateLimitError
from spiderforge.contracts.models import AimdConfig, BreakerConfig, RateLimitConfig, SiteConfig
from spiderforge.monitoring import metrics

Clock = Callable[[], float]


class TokenBucket:
    """Classic lazy-refill token bucket. Pure math — no asyncio."""

    def __init__(self, rate: float, burst: int, clock: Clock = time.monotonic) -> None:
        if rate <= 0 or burst < 1:
            raise RateLimitError(f"invalid bucket: rate={rate} burst={burst}")
        self.rate = rate
        self.burst = burst
        self._tokens = float(burst)
        self._last_refill = clock()
        self._clock = clock

    def wait_for_token(self) -> float:
        """Seconds to wait before a token is available (0.0 = take it now).

        Consumes one token when it returns 0.0.
        """
        now = self._clock()
        elapsed = now - self._last_refill
        self._tokens = min(float(self.burst), self._tokens + elapsed * self.rate)
        self._last_refill = now
        if self._tokens >= 1.0:
            self._tokens -= 1.0
            return 0.0
        return (1.0 - self._tokens) / self.rate


class AimdLimiter:
    """Adaptive concurrency limiter: AIMD on error ratio and p99 latency."""

    def __init__(self, cfg: AimdConfig) -> None:
        self.cfg = cfg
        self._capacity = cfg.initial_concurrency
        self._inflight = 0
        self._window: deque[tuple[bool, float]] = deque()
        self._cond = asyncio.Condition()

    @property
    def capacity(self) -> int:
        return self._capacity

    async def acquire(self) -> None:
        async with self._cond:
            await self._cond.wait_for(lambda: self._inflight < self._capacity)
            self._inflight += 1

    async def release(self, ok: bool, latency_ms: float) -> None:
        async with self._cond:
            self._inflight -= 1
            self._window.append((ok, latency_ms))
            if len(self._window) >= self.cfg.window_requests:
                self._adjust()
            self._cond.notify_all()

    def _adjust(self) -> None:
        outcomes = list(self._window)
        self._window.clear()
        errors = sum(1 for ok, _ in outcomes if not ok)
        latencies = sorted(ms for _, ms in outcomes)
        # Nearest-rank p99: with small windows this lands on the max, which
        # is the right behaviour — one slow outlier should throttle.
        p99 = latencies[math.ceil(0.99 * len(latencies)) - 1]
        if (
            errors / len(outcomes) > self.cfg.error_ratio_threshold
            or p99 > self.cfg.latency_p99_ms
        ):
            self._capacity = max(1, self._capacity // 2)
        else:
            self._capacity = min(self.cfg.max_concurrency, self._capacity + self.cfg.additive_step)


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


@dataclass
class CircuitBreaker:
    """Per-domain fail-fast on sustained breakage.

    429s are reported by callers as ``rate_limited=True`` and never counted
    as failures: rate limiting is expected behaviour, not breakage.
    """

    cfg: BreakerConfig
    clock: Clock = time.monotonic
    state: CircuitState = CircuitState.CLOSED
    _outcomes: deque[bool] = field(default_factory=deque)
    _opened_at: float | None = None
    _half_open_inflight: int = 0

    @property
    def _window_cap(self) -> int:
        """Sliding window is larger than min_samples so the ratio is stable."""
        return max(20, 4 * self.cfg.min_samples)

    def allow(self) -> bool:
        """May a request proceed? Returns False when fail-fast is active."""
        if self.state == CircuitState.CLOSED:
            return True
        if self.state == CircuitState.OPEN:
            if self.clock() - (self._opened_at or 0.0) >= self.cfg.recovery_timeout_s:
                self.state = CircuitState.HALF_OPEN
                self._half_open_inflight = 0
            else:
                return False
        # HALF_OPEN: allow only the configured number of probes.
        if self._half_open_inflight < self.cfg.half_open_probes:
            self._half_open_inflight += 1
            return True
        return False

    def record(self, ok: bool, rate_limited: bool = False) -> None:
        failure = not ok and not rate_limited
        if self.state == CircuitState.CLOSED:
            self._outcomes.append(failure)
            if len(self._outcomes) > self._window_cap:
                self._outcomes.popleft()
            if len(self._outcomes) >= self.cfg.min_samples:
                failures = sum(1 for f in self._outcomes if f)
                if failures / len(self._outcomes) >= self.cfg.failure_threshold:
                    self._trip()
        elif self.state == CircuitState.HALF_OPEN:
            self._half_open_inflight = max(0, self._half_open_inflight - 1)
            if failure:
                self._trip()
            else:
                self.state = CircuitState.CLOSED
                self._outcomes.clear()

    def _trip(self) -> None:
        self.state = CircuitState.OPEN
        self._opened_at = self.clock()
        self._outcomes.clear()


class DomainLimiter:
    """Composes bucket + AIMD + breaker per domain behind ports.RateLimiter."""

    def __init__(self, configs: dict[str, RateLimitConfig]) -> None:
        self._configs = configs
        self._buckets: dict[str, TokenBucket] = {}
        self._aimds: dict[str, AimdLimiter] = {}
        self._breakers: dict[str, CircuitBreaker] = {}

    def _parts(self, domain: str) -> tuple[TokenBucket, AimdLimiter, CircuitBreaker]:
        cfg = self._configs.get(domain) or RateLimitConfig()
        if domain not in self._buckets:
            self._buckets[domain] = TokenBucket(cfg.bucket.rate, cfg.bucket.burst)
            self._aimds[domain] = AimdLimiter(cfg.aimd)
            self._breakers[domain] = CircuitBreaker(cfg.circuit_breaker)
        return self._buckets[domain], self._aimds[domain], self._breakers[domain]

    async def acquire(self, domain: str) -> None:
        bucket, aimd, breaker = self._parts(domain)
        if not breaker.allow():
            raise CircuitOpenError(f"https://{domain}/", "circuit breaker open")
        wait = bucket.wait_for_token()
        if wait > 0:
            metrics.TOKEN_BUCKET_WAIT.labels(domain=domain).observe(wait)
            await asyncio.sleep(wait)
        await aimd.acquire()
        self._publish_state(domain, breaker, aimd)

    async def release(
        self,
        domain: str,
        ok: bool,
        status_code: int | None,
        latency_ms: float,
    ) -> None:
        _, aimd, breaker = self._parts(domain)
        rate_limited = status_code == 429
        breaker.record(ok, rate_limited=rate_limited)
        await aimd.release(ok and not rate_limited, latency_ms)
        self._publish_state(domain, breaker, aimd)

    def capacity(self, domain: str) -> int:
        _, aimd, _ = self._parts(domain)
        return aimd.capacity

    @staticmethod
    def _publish_state(domain: str, breaker: CircuitBreaker, aimd: AimdLimiter) -> None:
        metrics.AIMD_CAPACITY.labels(domain=domain).set(aimd.capacity)
        metrics.CIRCUIT_BREAKER_STATE.labels(domain=domain).set(
            {CircuitState.CLOSED: 0, CircuitState.OPEN: 1, CircuitState.HALF_OPEN: 2}[
                breaker.state
            ]
        )


def build_limiter(sites: dict[str, SiteConfig]) -> DomainLimiter:
    """Build the global limiter from site configs, keyed by domain.

    Sites declare rate limits; domains are the actual limit scope. A domain
    served by multiple site configs uses the most conservative config.
    """
    configs: dict[str, RateLimitConfig] = {}
    for site in sites.values():
        for domain in site.effective_domains():
            existing = configs.get(domain)
            if existing is None or site.rate_limit.bucket.rate < existing.bucket.rate:
                configs[domain] = site.rate_limit
    return DomainLimiter(configs)
