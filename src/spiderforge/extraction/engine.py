"""The extraction engine — config-driven, no site knowledge in core.

For each item on the page (single / JSON-LD array / CSS list / XPath list),
each field walks its ordered strategy chain: first success wins, and the
provenance (which strategy produced the value) is recorded. Failures feed
selector health; a required field with every strategy failing is reported
as missing. All coercion is strict — a value that cannot become its target
type counts as a strategy failure.
"""

from __future__ import annotations

from typing import Any

import jmespath
from parsel import Selector

from spiderforge.contracts.models import (
    ExtractionResult,
    FieldSpec,
    ItemsKind,
    RawExtraction,
    SelectorStrategy,
    SiteConfig,
)
from spiderforge.extraction.health import SelectorHealthTracker
from spiderforge.extraction.plugins import PluginRegistry
from spiderforge.extraction.strategies import ParsedPage, resolve_strategy
from spiderforge.extraction.transforms import apply_transforms, coerce_field
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics

log = slog.get_logger("extraction")


class ExtractionEngine:
    def __init__(
        self,
        health: SelectorHealthTracker | None = None,
        plugins: PluginRegistry | None = None,
    ) -> None:
        self._health = health
        self._plugins = plugins or PluginRegistry()

    async def extract(self, html: bytes, config: SiteConfig) -> ExtractionResult:
        page = ParsedPage(html)
        result = ExtractionResult()
        for scope, item_json in self._items(page, config):
            extraction = await self._extract_item(page, scope, item_json, config)
            result.items.append(extraction)
        return result

    # ------------------------------------------------------------ items

    def _items(
        self, page: ParsedPage, config: SiteConfig
    ) -> list[tuple[Selector | None, dict[str, Any] | None]]:
        """Locate the repeatable items on the page."""
        items = config.items
        if items.kind == ItemsKind.SINGLE:
            return [(None, None)]
        if items.kind == ItemsKind.JSONLD:
            assert items.selector is not None
            try:
                found = jmespath.search(items.selector, page.jsonld_search_space())
            except jmespath.exceptions.JMESPathError:
                return []
            if not isinstance(found, list):
                return []
            return [(None, obj) for obj in found if isinstance(obj, dict)]
        if items.kind == ItemsKind.JSON:
            assert items.selector is not None
            if page.json_search_space() is None:
                return []
            try:
                found = jmespath.search(items.selector, page.json_search_space())
            except jmespath.exceptions.JMESPathError:
                return []
            if not isinstance(found, list):
                return []
            return [(None, obj) for obj in found if isinstance(obj, dict)]
        if items.kind == ItemsKind.CSS:
            assert items.selector is not None
            return [(sel, None) for sel in page.selector.css(items.selector)]
        if items.kind == ItemsKind.XPATH:
            assert items.selector is not None
            return [(sel, None) for sel in page.selector.xpath(items.selector)]
        return []  # pragma: no cover - exhaustive enum

    # ------------------------------------------------------------ fields

    async def _extract_item(
        self,
        page: ParsedPage,
        item_scope: Selector | None,
        item_json: dict[str, Any] | None,
        config: SiteConfig,
    ) -> RawExtraction:
        payload: dict[str, Any] = {}
        sources: dict[str, str] = {}

        for field in config.fields:
            value, strategy = await self._resolve_field(
                page, item_scope, item_json, field, config
            )
            if value is None:
                if field.default is not None:
                    payload[field.name] = field.default
                    sources[field.name] = "default"
                elif field.required:
                    metrics.MISSING_FIELDS.labels(config.slug, field.name).inc()
                    log.warning(
                        "field_missing",
                        site=config.slug,
                        field=field.name,
                    )
                continue
            payload[field.name] = value
            sources[field.name] = strategy

        return RawExtraction(payload=payload, field_sources=sources)

    async def _resolve_field(
        self,
        page: ParsedPage,
        item_scope: Selector | None,
        item_json: dict[str, Any] | None,
        field: FieldSpec,
        config: SiteConfig,
    ) -> tuple[object | None, str]:
        """Walk the strategy chain; return (coerced value, provenance)."""
        for index, strategy in enumerate(field.strategies):
            if self._health is not None and self._health.is_disabled(
                config.slug, field.name, index
            ):
                continue
            raw = resolve_strategy(
                strategy, page, item_scope, item_json, self._plugins
            )
            if raw is None or not raw.strip():
                await self._record_health(config, field, index, strategy, ok=False)
                continue
            try:
                transformed = apply_transforms(raw, strategy.transforms)
                value = coerce_field(transformed, field.type)
            except (ValueError, IndexError, KeyError):
                # Coercion failure = strategy failure (drives health), never silent.
                await self._record_health(config, field, index, strategy, ok=False)
                continue
            await self._record_health(config, field, index, strategy, ok=True)
            return value, f"{strategy.kind.value}:{strategy.selector}"
        return None, ""

    async def _record_health(
        self,
        config: SiteConfig,
        field: FieldSpec,
        index: int,
        strategy: SelectorStrategy,
        ok: bool,
    ) -> None:
        if self._health is None:
            return
        await self._health.record(
            config.slug, field.name, index, ok, strategy.kind.value
        )

    async def flush_health(self) -> None:
        """Persist the job's aggregated selector-health deltas (issue #88).

        Called by the pipeline stage once per job (success or failure);
        extraction itself only aggregates in memory.
        """
        if self._health is not None:
            await self._health.flush()
