"""Parser plugins — the escape hatch for exotic sites.

A plugin is needed ONLY when a site's structure cannot be expressed in YAML.
Everything else stays configuration. Plugins are loaded by dotted path from
``parser_plugin`` in the site config; the core never hardcodes any site.
"""

from __future__ import annotations

import importlib
from typing import TYPE_CHECKING, Any

from parsel import Selector

from spiderforge.contracts.models import SelectorStrategy, SiteConfig
from spiderforge.monitoring import logging as slog

if TYPE_CHECKING:
    from spiderforge.extraction.strategies import ParsedPage

log = slog.get_logger("plugins")


class SiteParserPlugin:
    """Base class for site-specific extraction logic.

    Subclasses live in the project's plugins directory (outside core) and
    are referenced by dotted path in site configs. The base implementation
    returns None for every field — subclasses override what they understand.
    """

    def extract_field(
        self,
        strategy: SelectorStrategy,
        page: ParsedPage,
        item_scope: Selector | None,
        item_json: dict[str, Any] | None,
    ) -> str | None:
        """Resolve a field for the given strategy name. None = failed."""
        del strategy, page, item_scope, item_json
        return None

    def discover_urls(
        self,
        page: ParsedPage,
        config: SiteConfig,
    ) -> list[str] | None:
        """Optional crawling hook: URLs this plugin wants enqueued.

        Called by the worker after every processed page when the site
        config names this plugin. Returned hrefs may be relative (they are
        resolved against the fetched page); core keeps the frontier
        guardrails — same-site http(s) only, fragments stripped, URLs
        already known to ``crawl_state`` never re-enqueued. None (the
        default) means the plugin has nothing to add.
        """
        del page, config
        return None


class PluginRegistry:
    def __init__(self) -> None:
        self._plugins: dict[str, SiteParserPlugin] = {}

    def load(self, dotted_path: str) -> SiteParserPlugin:
        """Import a plugin class by dotted path ('module.ClassName')."""
        if dotted_path in self._plugins:
            return self._plugins[dotted_path]
        module_path, _, class_name = dotted_path.rpartition(".")
        if not module_path or not class_name:
            raise ImportError(f"invalid plugin path: {dotted_path!r}")
        module = importlib.import_module(module_path)
        cls = getattr(module, class_name)
        plugin = cls()
        if not isinstance(plugin, SiteParserPlugin):
            raise TypeError(
                f"{dotted_path} must be a SiteParserPlugin subclass"
            )
        self._plugins[dotted_path] = plugin
        log.info("plugin.loaded", plugin=dotted_path)
        return plugin

    def get_for_strategy(self, plugin_path: str) -> SiteParserPlugin | None:
        """Resolve the plugin configured for a plugin-kind strategy.

        The strategy's selector holds the dotted path when it names a
        specific plugin, e.g. ``selector: "plugins.my_site.MySitePlugin"``.
        """
        try:
            return self.load(plugin_path)
        except (ImportError, TypeError) as exc:
            log.error("plugin.load_failed", plugin=plugin_path, error=str(exc))
            return None
