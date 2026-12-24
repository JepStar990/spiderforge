"""Selector health tracking — the anti-breakage signal layer.

Every strategy attempt is recorded: successes, failures, consecutive
failures, last success. A strategy with >= ``unhealthy_threshold``
consecutive failures is disabled for ``cooldown_s`` and the engine
auto-degrades to the next fallback in the chain. Metrics are published
for alert rules; counters are persisted for post-mortems.

Persistence is batched (issue #88): ``record`` aggregates outcomes in
memory and ``flush`` writes one delta per (site, field, strategy) key per
job. A 634-item day-feed with ~4 fields used to issue ~2,500 upserts per
job; under the two-node deployment those contended on the same rows.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field

from spiderforge.monitoring import metrics
from spiderforge.ports import SelectorHealthDelta, StorageRepository


@dataclass
class _RuntimeHealth:
    consecutive_failures: int = 0
    disabled_until: float = 0.0


@dataclass
class _Pending:
    successes: int = 0
    failures: int = 0
    last_ok: bool = False
    contains_success: bool = False
    initial_consecutive: int = 0


@dataclass
class SelectorHealthTracker:
    storage: StorageRepository
    unhealthy_threshold: int = 50
    cooldown_s: float = 300.0

    _runtime: dict[tuple[str, str, int], _RuntimeHealth] = field(default_factory=dict)
    _pending: dict[tuple[str, str, int], _Pending] = field(default_factory=dict)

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
        pending = self._pending.setdefault(
            key, _Pending(initial_consecutive=state.consecutive_failures)
        )

        if ok:
            state.consecutive_failures = 0
            state.disabled_until = 0.0
            pending.successes += 1
            pending.last_ok = True
            pending.contains_success = True
        else:
            state.consecutive_failures += 1
            metrics.SELECTOR_FAILURES.labels(site_slug, field, kind).inc()
            if state.consecutive_failures >= self.unhealthy_threshold:
                state.disabled_until = time.monotonic() + self.cooldown_s
            pending.failures += 1
            pending.last_ok = False
        metrics.SELECTOR_CONSECUTIVE_FAILURES.labels(site_slug, field, kind).set(
            state.consecutive_failures
        )

    async def flush(self) -> None:
        """Persist the aggregated deltas in one batched repository write.

        Idempotent-safe: on a failed write the pending deltas stay queued
        and land with the next flush. Runtime disable state is unaffected.
        """
        if not self._pending:
            return
        entries: list[SelectorHealthDelta] = []
        for (site_slug, field_name, strategy_index), pending in self._pending.items():
            consecutive_delta = 0
            if not pending.last_ok:
                final = self._runtime[
                    (site_slug, field_name, strategy_index)
                ].consecutive_failures
                # A success mid-batch reset the streak: only the failures
                # since the last success count. Otherwise the net change is
                # final minus the value at the batch start.
                consecutive_delta = (
                    final if pending.contains_success else final - pending.initial_consecutive
                )
            entries.append(
                SelectorHealthDelta(
                    site_slug=site_slug,
                    field=field_name,
                    strategy_index=strategy_index,
                    successes=pending.successes,
                    failures=pending.failures,
                    last_ok=pending.last_ok,
                    consecutive_delta=consecutive_delta,
                )
            )
        await self.storage.record_selector_health_batch(entries)
        self._pending.clear()
