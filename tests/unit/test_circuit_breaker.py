"""Circuit breaker state machine — fake clock, full transition coverage."""

from __future__ import annotations

from spiderforge.contracts.models import BreakerConfig
from spiderforge.http import CircuitBreaker, CircuitState


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t

    def advance(self, seconds: float) -> None:
        self.t += seconds


def breaker(**overrides: object) -> tuple[CircuitBreaker, FakeClock]:
    clock = FakeClock()
    base: dict[str, object] = {
        "failure_threshold": 0.5,
        "min_samples": 4,
        "recovery_timeout_s": 30.0,
        "half_open_probes": 2,
    }
    base.update(overrides)
    return CircuitBreaker(BreakerConfig.model_validate(base), clock=clock), clock


class TestCircuitBreaker:
    def test_starts_closed(self) -> None:
        b, _ = breaker()
        assert b.state == CircuitState.CLOSED
        assert b.allow()

    def test_trips_after_sustained_failures(self) -> None:
        b, _ = breaker()
        for _ in range(2):
            b.record(False)
        assert b.state == CircuitState.CLOSED  # below min_samples
        for _ in range(2):
            b.record(False)
        assert b.state == CircuitState.OPEN
        assert not b.allow()  # fail fast, no requests sent

    def test_successes_keep_circuit_closed(self) -> None:
        b, _ = breaker()
        for _ in range(10):
            b.record(True)
        assert b.state == CircuitState.CLOSED

    def test_below_threshold_ratio_does_not_trip(self) -> None:
        b, _ = breaker()
        for _ in range(3):
            b.record(True)
            b.record(True)
            b.record(False)
        # 3 failures / 9 outcomes = 0.33 < 0.5 -> circuit stays closed
        assert b.state == CircuitState.CLOSED

    def test_rate_limited_never_breaks_circuit(self) -> None:
        b, _ = breaker()
        for _ in range(10):
            b.record(False, rate_limited=True)  # 429s
        assert b.state == CircuitState.CLOSED

    def test_open_until_recovery_then_half_open(self) -> None:
        b, clock = breaker()
        for _ in range(4):
            b.record(False)
        assert b.state == CircuitState.OPEN
        clock.advance(10.0)
        assert not b.allow()  # still within recovery timeout
        clock.advance(30.0)
        assert b.allow()  # half-open probe permitted
        assert b.state == CircuitState.HALF_OPEN

    def test_half_open_probe_success_closes(self) -> None:
        b, clock = breaker()
        for _ in range(4):
            b.record(False)
        clock.advance(30.0)
        assert b.allow()
        b.record(True)
        assert b.state == CircuitState.CLOSED

    def test_half_open_probe_failure_reopens(self) -> None:
        b, clock = breaker()
        for _ in range(4):
            b.record(False)
        clock.advance(30.0)
        assert b.allow()
        b.record(False)
        assert b.state == CircuitState.OPEN

    def test_half_open_probe_limit(self) -> None:
        b, clock = breaker()
        for _ in range(4):
            b.record(False)
        clock.advance(30.0)
        assert b.allow()
        assert b.allow()
        assert not b.allow()  # probe budget (2) exhausted
