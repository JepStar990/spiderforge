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
from typing import Protocol

from redis.asyncio import Redis

from spiderforge.contracts.errors import CircuitOpenError, RateLimitError
from spiderforge.contracts.models import (
    AimdConfig,
    BreakerConfig,
    BucketConfig,
    RateLimitConfig,
    SiteConfig,
)
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics

log = slog.get_logger("ratelimit")

Clock = Callable[[], float]


class RateLimitCoordinationError(Exception):
    """Shared rate-limit coordination (Redis) is unavailable in distributed
    mode. Fail-closed: the caller DEFERS the job instead of fetching under a
    weakened budget — two independent workers must never collectively exceed
    a site's permitted request rate (issue #79)."""


def log_local_fallback(key: str) -> None:
    log.error("redis_bucket_fallback", bucket=key)


class BucketBackend(Protocol):
    """A token bucket the limiter can await. Local (per-process) by default;
    Redis-coordinated (shared across workers) in distributed mode."""

    async def wait(self) -> float: ...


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


class LocalBucket:
    """Per-process token bucket (the default single-worker mode)."""

    def __init__(self, cfg: BucketConfig) -> None:
        self._bucket = TokenBucket(cfg.rate, cfg.burst)

    async def wait(self) -> float:
        return self._bucket.wait_for_token()


# One atomic take: read -> refill -> decrement -> return wait time. Every
# worker consumes the SAME bucket, so the domain sees one global rate.
_LUA_TAKE = """
local key = KEYS[1]
local rate = tonumber(ARGV[1])
local burst = tonumber(ARGV[2])
local now = tonumber(ARGV[3])
local tokens = tonumber(redis.call('get', key)) or burst
local last = tonumber(redis.call('get', key .. ':t')) or now
tokens = math.min(burst, tokens + (now - last) * rate)
redis.call('set', key .. ':t', now)
if tokens >= 1 then
  redis.call('set', key, tokens - 1)
  return 0
end
redis.call('set', key, tokens)
-- Redis truncates Lua number results to integers: return a STRING.
return tostring((1 - tokens) / rate)
"""


class RedisBucket:
    """Shared token bucket coordinated through Redis (distributed mode).

    ``fail_closed`` (distributed deployments): a Redis outage raises
    RateLimitCoordinationError — jobs defer rather than fetch under a
    weakened budget. ``fail_closed=False`` (tests, standalone): falls back to
    a local bucket so a single worker keeps crawling politely.
    """

    def __init__(
        self,
        redis: Redis[bytes],
        domain: str,
        cfg: BucketConfig,
        *,
        fail_closed: bool = False,
    ) -> None:
        self._redis = redis
        self._key = f"rl:{domain}"
        self._rate = cfg.rate
        self._burst = cfg.burst
        self._fail_closed = fail_closed
        self._fallback = TokenBucket(cfg.rate, cfg.burst)
        self._warned = False

    async def wait(self) -> float:
        try:
            wait = await self._redis.eval(  # type: ignore[no-untyped-call]
                _LUA_TAKE, 1, self._key, self._rate, self._burst, time.time()
            )
            return float(wait)
        except Exception as exc:
            if not self._warned:
                self._warned = True
                log_local_fallback(self._key)
            if self._fail_closed:
                raise RateLimitCoordinationError(
                    f"redis coordination unavailable for {self._key}"
                ) from exc
            return self._fallback.wait_for_token()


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


BucketFactory = Callable[[str, BucketConfig], BucketBackend]


def _local_bucket_factory(domain: str, cfg: BucketConfig) -> BucketBackend:
    del domain
    return LocalBucket(cfg)


class DomainLimiter:
    """Composes bucket + AIMD + breaker per domain behind ports.RateLimiter.

    ``bucket_factory`` decides the bucket scope: local per-process (default)
    or Redis-coordinated (distributed mode). AIMD and the circuit breaker
    stay per-process — each worker adapts its own concurrency, while the
    shared bucket enforces the global polite rate.
    """

    def __init__(
        self,
        configs: dict[str, RateLimitConfig],
        bucket_factory: BucketFactory | None = None,
    ) -> None:
        self._configs = configs
        self._bucket_factory = bucket_factory or _local_bucket_factory
        self._buckets: dict[str, BucketBackend] = {}
        self._aimds: dict[str, AimdLimiter] = {}
        self._breakers: dict[str, CircuitBreaker] = {}

    def _parts(self, domain: str) -> tuple[BucketBackend, AimdLimiter, CircuitBreaker]:
        cfg = self._configs.get(domain) or RateLimitConfig()
        if domain not in self._buckets:
            self._buckets[domain] = self._bucket_factory(domain, cfg.bucket)
            self._aimds[domain] = AimdLimiter(cfg.aimd)
            self._breakers[domain] = CircuitBreaker(cfg.circuit_breaker)
        return self._buckets[domain], self._aimds[domain], self._breakers[domain]

    async def acquire(self, domain: str) -> None:
        bucket, aimd, breaker = self._parts(domain)
        if not breaker.allow():
            raise CircuitOpenError(f"https://{domain}/", "circuit breaker open")
        wait = await bucket.wait()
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


def build_limiter(
    sites: dict[str, SiteConfig], redis: Redis[bytes] | None = None
) -> DomainLimiter:
    """Build the global limiter from site configs, keyed by domain.

    Sites declare rate limits; domains are the actual limit scope. A domain
    served by multiple site configs uses the most conservative config. With
    a Redis client, buckets become shared across workers (distributed mode).
    """
    configs: dict[str, RateLimitConfig] = {}
    for site in sites.values():
        for domain in site.effective_domains():
            existing = configs.get(domain)
            if existing is None or site.rate_limit.bucket.rate < existing.bucket.rate:
                configs[domain] = site.rate_limit

    if redis is None:
        return DomainLimiter(configs)
    # Distributed mode: shared buckets fail CLOSED on coordination loss
    # (issue #79) — independent workers never exceed a site's budget.
    return DomainLimiter(
        configs,
        bucket_factory=lambda domain, cfg: RedisBucket(
            redis, domain, cfg, fail_closed=True
        ),
    )
