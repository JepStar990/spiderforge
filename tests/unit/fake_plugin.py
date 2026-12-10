"""Fake parser plugins used by plugin-registry and plugin-discovery tests."""

from __future__ import annotations

from typing import Any

from parsel import Selector

from spiderforge.contracts.models import SelectorStrategy, SiteConfig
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


class FrontierPlugin(SiteParserPlugin):
    """Implements only the crawl frontier hook: offers two extra URLs."""

    def discover_urls(
        self,
        page: ParsedPage,
        config: SiteConfig,
    ) -> list[str] | None:
        del page
        return [f"{config.base_url}/page/hello", f"{config.base_url}/page/mutable"]


class ScriptedFrontierPlugin(SiteParserPlugin):
    """Returns whatever frontier URLs a test scripted via the class attribute.

    Lives here (not in a test module) because the registry imports plugins
    by dotted path — a test module would be loaded twice under pytest and
    the scripted state would land on the wrong class object.
    """

    urls: list[str] | None = None

    def discover_urls(
        self,
        page: ParsedPage,
        config: SiteConfig,
    ) -> list[str] | None:
        del page, config
        return self.urls


class NotAPlugin:
    """Deliberately not a SiteParserPlugin — the registry must reject it."""
