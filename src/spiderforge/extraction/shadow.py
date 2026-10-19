"""Shadow-mode parser evaluation and auto-promotion.

When a site config's ``version`` exceeds the stored ACTIVE version, the new
config runs in shadow: every fetched page is parsed with BOTH configs (one
fetch, two parses — no extra traffic). The stored results come from the
ACTIVE config; the shadow config only contributes comparison statistics.

Promotion: after ``min_batches`` shadow batches in which the shadow config
fills every required field at least as well as the active config, the shadow
becomes active automatically. A losing shadow alerts — it never ships.
"""

from __future__ import annotations

from dataclasses import dataclass

from spiderforge.contracts.models import RawExtraction, SiteConfig
from spiderforge.extraction.engine import ExtractionEngine
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.ports import StorageRepository

log = slog.get_logger("shadow")


@dataclass
class ShadowDecision:
    store_config: SiteConfig
    shadow_config: SiteConfig | None


class ShadowRunner:
    def __init__(
        self,
        engine: ExtractionEngine,
        storage: StorageRepository,
        min_batches: int = 10,
    ) -> None:
        self._engine = engine
        self._storage = storage
        self._min_batches = min_batches

    async def resolve(self, config: SiteConfig) -> ShadowDecision:
        """Decide which config feeds storage and which (if any) shadows."""
        active = await self._storage.get_active_config(config.slug)
        if active is None:
            # First sighting: the YAML becomes active immediately.
            await self._storage.set_active_config(config.slug, config)
            return ShadowDecision(store_config=config, shadow_config=None)
        if config.version > active.version:
            return ShadowDecision(store_config=active, shadow_config=config)
        return ShadowDecision(store_config=config, shadow_config=None)

    async def evaluate(
        self, html: bytes, active: SiteConfig, shadow: SiteConfig
    ) -> None:
        """Parse the same HTML with both configs and record the verdict."""
        active_result = await self._engine.extract(html, active)
        shadow_result = await self._engine.extract(html, shadow)

        active_filled = self._filled_required(active_result.items, active)
        shadow_filled = self._filled_required(shadow_result.items, shadow)

        if active_filled == 0:
            # Inconclusive: the page itself has nothing (or the ACTIVE config
            # is broken — its own alerts cover that). Never counts toward
            # promotion of the shadow.
            log.info("shadow_batch_inconclusive", site=active.slug)
            return

        passed = shadow_filled >= active_filled
        stats = await self._storage.get_shadow_stats(active.slug)
        evaluated = stats.get("evaluated", 0) + 1
        passed_count = stats.get("passed", 0) + (1 if passed else 0)
        await self._storage.set_shadow_stats(
            active.slug, {"evaluated": evaluated, "passed": passed_count}
        )

        if not passed:
            log.warning(
                "shadow_batch_failed",
                site=active.slug,
                shadow_version=shadow.version,
                active_filled=active_filled,
                shadow_filled=shadow_filled,
            )
            return

        log.info(
            "shadow_batch_passed",
            site=active.slug,
            evaluated=evaluated,
            passed=passed_count,
        )
        if evaluated >= self._min_batches and passed_count == evaluated:
            await self.promote(shadow)

    async def promote(self, shadow: SiteConfig) -> None:
        await self._storage.set_active_config(shadow.slug, shadow)
        await self._storage.set_shadow_stats(shadow.slug, {"evaluated": 0, "passed": 0})
        metrics.PROMOTIONS.labels(shadow.slug).inc()
        log.info(
            "shadow_promoted",
            site=shadow.slug,
            version=shadow.version,
        )

    @staticmethod
    def _filled_required(items: list[RawExtraction], config: SiteConfig) -> int:
        required = {f.name for f in config.fields if f.required}
        return sum(
            1
            for item in items
            for name in required
            if item.payload.get(name) is not None
        )
