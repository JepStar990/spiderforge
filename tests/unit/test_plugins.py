"""Plugin registry: loading by dotted path, caching, failure modes."""

from __future__ import annotations

import pytest

from spiderforge.contracts.models import SelectorStrategy
from spiderforge.extraction import PluginRegistry
from spiderforge.extraction.strategies import ParsedPage, resolve_strategy


class TestPluginRegistry:
    def test_loads_plugin_by_dotted_path(self) -> None:
        registry = PluginRegistry()
        plugin = registry.load("tests.unit.fake_plugin.FakePlugin")
        assert plugin is not None

    def test_caches_loaded_plugins(self) -> None:
        registry = PluginRegistry()
        first = registry.load("tests.unit.fake_plugin.FakePlugin")
        second = registry.load("tests.unit.fake_plugin.FakePlugin")
        assert first is second

    def test_invalid_path_raises_import_error(self) -> None:
        registry = PluginRegistry()
        with pytest.raises(ImportError):
            registry.load("no-dots-here")

    def test_unknown_module_raises(self) -> None:
        registry = PluginRegistry()
        with pytest.raises(ImportError):
            registry.load("nonexistent.module.Class")

    def test_non_plugin_class_rejected(self) -> None:
        registry = PluginRegistry()
        with pytest.raises(TypeError, match="SiteParserPlugin"):
            registry.load("tests.unit.fake_plugin.NotAPlugin")

    def test_get_for_strategy_returns_none_on_failure(self) -> None:
        registry = PluginRegistry()
        assert registry.get_for_strategy("broken.path.Class") is None

    def test_plugin_strategy_resolves_via_plugin(self) -> None:
        registry = PluginRegistry()
        registry.load("tests.unit.fake_plugin.FakePlugin")
        strategy = SelectorStrategy.model_validate(
            {
                "kind": "plugin",
                "selector": "tests.unit.fake_plugin.FakePlugin",
            }
        )
        page = ParsedPage(b"<html><body>irrelevant</body></html>")
        out = resolve_strategy(strategy, page, None, None, registry)
        assert out == "plugin-value"
