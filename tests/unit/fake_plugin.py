"""A fake parser plugin used by plugin-registry tests."""

from __future__ import annotations

from typing import Any

from parsel import Selector

from spiderforge.contracts.models import SelectorStrategy
from spiderforge.extraction import SiteParserPlugin
from spiderforge.extraction.strategies import ParsedPage


class FakePlugin(SiteParserPlugin):
    def extract_field(
        self,
        strategy: SelectorStrategy,
        page: ParsedPage,
        item_scope: Selector | None,
        item_json: dict[str, Any] | None,
    ) -> str | None:
        del strategy, page, item_scope, item_json
        return "plugin-value"


class NotAPlugin:
    """Deliberately not a SiteParserPlugin — the registry must reject it."""
