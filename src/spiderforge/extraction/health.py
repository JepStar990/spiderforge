"""Selector health tracking — the anti-breakage signal layer.

Every strategy attempt is recorded: successes, failures, consecutive
failures, last success. A strategy with >= ``unhealthy_threshold``
consecutive failures is disabled for ``cooldown_s`` and the engine
auto-degrades to the next fallback in the chain. Metrics are published
for alert rules; counters are persisted for post-mortems.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from spiderforge.monitoring import metrics
from spiderforge.ports import StorageRepository


@dataclass
class _RuntimeHealth:
    consecutive_failures: int = 0
    disabled_until: float = 0.0


@dataclass
class SelectorHealthTracker:
    storage: StorageRepository
    unhealthy_threshold: int = 50
    cooldown_s: float = 300.0

    _runtime: dict[tuple[str, str, int], _RuntimeHealth] = field(default_factory=dict)

    def is_disabled(self, site_slug: str, field: str, strategy_index: int) -> bool:
        state = self._runtime.get((site_slug, field, strategy_index))
        if state is None:
            return False
        if state.disabled_until > time.monotonic():
            return True
        # Cooldown elapsed: allow probing again.
        state.disabled_until = 0.0
        return False

    async def record(
        self,
        site_slug: str,
        field: str,
        strategy_index: int,
        ok: bool,
        kind: str,
    ) -> None:
        key = (site_slug, field, strategy_index)
        state = self._runtime.setdefault(key, _RuntimeHealth())

        await self.storage.record_selector_health(site_slug, field, strategy_index, ok)

        if ok:
            state.consecutive_failures = 0
            state.disabled_until = 0.0
        else:
            state.consecutive_failures += 1
            metrics.SELECTOR_FAILURES.labels(site_slug, field, kind).inc()
            if state.consecutive_failures >= self.unhealthy_threshold:
                state.disabled_until = time.monotonic() + self.cooldown_s
        metrics.SELECTOR_CONSECUTIVE_FAILURES.labels(site_slug, field, kind).set(
            state.consecutive_failures
        )
