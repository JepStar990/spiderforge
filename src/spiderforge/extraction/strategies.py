"""Selector strategy resolvers — each maps a strategy declaration to a value.

Resolution preference (config declares the order): structured data first
(JSON-LD is the most stable signal on modern sites), then semantic HTML
(microdata/stable attributes), then geometry (CSS/XPath), then patterns.
Every resolver returns ``str | None``; None means "this strategy failed,
try the next one".
"""

from __future__ import annotations

import json
import re
from typing import Any

import jmespath
from parsel import Selector

from spiderforge.contracts.models import SelectorStrategy, StrategyKind
from spiderforge.extraction.plugins import PluginRegistry


class ParsedPage:
    """Everything the resolvers can see: parsed DOM, JSON-LD graph, page text."""

    def __init__(self, html: bytes) -> None:
        self.html = html
        # Force html: parsel auto-detects JSON bodies and builds a
        # type="json" Selector whose xpath() then raises.
        self.selector = Selector(
            text=html.decode("utf-8", errors="replace"), type="html"
        )
        self.jsonld_objects: list[dict[str, Any]] = self._extract_jsonld()
        self.json_root: Any = self._try_json_root()
        self.text = " ".join(self.selector.xpath("//text()").getall())

    def _try_json_root(self) -> Any:
        """A JSON API body (not HTML) becomes the jmespath space for `json`
        strategies. Detection is content-based: HTML never begins with { or [."""
        stripped = self.html.strip()
        if not stripped.startswith((b"{", b"[")):
            return None
        try:
            return json.loads(stripped)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return None

    def json_search_space(self) -> Any:
        """The decoded JSON body, or None for HTML pages."""
        return self.json_root

    def _extract_jsonld(self) -> list[dict[str, Any]]:
        objects: list[dict[str, Any]] = []
        for node in self.selector.xpath(
            '//script[@type="application/ld+json"]/text()'
        ).getall():
            try:
                parsed = json.loads(node)
            except json.JSONDecodeError:
                continue  # malformed JSON-LD block — the site's fault, skip
            if isinstance(parsed, dict):
                objects.append(_normalize_jsonld(parsed))
                for graph_entry in parsed.get("@graph", []):
                    if isinstance(graph_entry, dict):
                        objects.append(_normalize_jsonld(graph_entry))
            elif isinstance(parsed, list):
                objects.extend(_normalize_jsonld(o) for o in parsed if isinstance(o, dict))
        return objects

    def jsonld_search_space(self) -> dict[str, Any]:
        """A synthetic object where jmespath expressions can run, e.g.
        ``graph[?type=='Article'].headline | [0]`` (both bare and @-prefixed
        keys are populated — JMESPath cannot reference ``@type`` directly)."""
        return {"@graph": self.jsonld_objects, "graph": self.jsonld_objects}


def _normalize_jsonld(obj: dict[str, Any]) -> dict[str, Any]:
    """Recursively copy a JSON-LD object, adding bare duplicates of @-prefixed
    keys so jmespath expressions can reference them."""
    normalized: dict[str, Any] = {}
    for key, value in obj.items():
        normalized[key] = _normalize_jsonld(value) if isinstance(value, dict) else value
        bare = key[1:] if key.startswith("@") else None
        # Add a bare duplicate (e.g. "type" for "@type") unless the object
        # already declares that exact bare key.
        if bare and bare not in obj and bare not in normalized:
            normalized[bare] = normalized[key]
    return normalized


def resolve_strategy(
    strategy: SelectorStrategy,
    page: ParsedPage,
    item_scope: Selector | None,
    item_json: dict[str, Any] | None,
    plugins: PluginRegistry | None,
) -> str | None:
    """Resolve one strategy to a raw string value, or None on failure."""
    kind = strategy.kind
    if kind == StrategyKind.JSONLD:
        return _resolve_jsonld(strategy, page, item_json)
    if kind == StrategyKind.JSON:
        return _resolve_json(strategy, page, item_json)
    if kind == StrategyKind.MICRODATA:
        return _resolve_microdata(strategy, item_scope or page.selector)
    if kind == StrategyKind.ATTRIBUTE:
        return _resolve_attribute(strategy, item_scope or page.selector)
    if kind == StrategyKind.CSS:
        return _resolve_css(strategy, item_scope or page.selector)
    if kind == StrategyKind.XPATH:
        return _resolve_xpath(strategy, item_scope or page.selector)
    if kind == StrategyKind.REGEX:
        return _resolve_regex(strategy, page)
    if kind == StrategyKind.PLUGIN:
        return _resolve_plugin(strategy, page, item_scope, item_json, plugins)
    return None  # pragma: no cover - exhaustive enum


def _resolve_jsonld(
    strategy: SelectorStrategy, page: ParsedPage, item_json: dict[str, Any] | None
) -> str | None:
    space: Any = item_json if item_json else page.jsonld_search_space()
    try:
        result = jmespath.search(strategy.selector, space)
    except jmespath.exceptions.JMESPathError:
        return None
    if result is None:
        return None
    if isinstance(result, list):
        if not result:
            return None
        result = result[0]
    if isinstance(result, dict):
        # Author-like objects: prefer .name, else fall back to str()
        result = result.get("name", result)
    if result is None:
        return None
    return str(result)


def _resolve_json(
    strategy: SelectorStrategy, page: ParsedPage, item_json: dict[str, Any] | None
) -> str | None:
    """jmespath into the decoded JSON API body (or one item of it)."""
    space: Any = item_json if item_json else page.json_search_space()
    if space is None:
        return None
    try:
        result = jmespath.search(strategy.selector, space)
    except jmespath.exceptions.JMESPathError:
        return None
    if result is None:
        return None
    if isinstance(result, list):
        if not result:
            return None
        result = result[0]
    if isinstance(result, dict):
        result = result.get("name", result)
    return str(result)


def _resolve_microdata(strategy: SelectorStrategy, scope: Selector) -> str | None:
    node = scope.css(f'[itemprop="{strategy.selector}"]')
    if not node:
        return None
    if strategy.attribute:
        value = node.attrib.get(strategy.attribute)
        if value is None:
            return None
        return value
    return node.xpath("string(.)").get()


def _resolve_attribute(strategy: SelectorStrategy, scope: Selector) -> str | None:
    node = scope.css(f"[{strategy.selector}]")
    if not node:
        return None
    return node.attrib.get(strategy.selector)


def _resolve_css(strategy: SelectorStrategy, scope: Selector) -> str | None:
    nodes = scope.css(strategy.selector)
    if not nodes:
        return None
    node = nodes[0]
    if strategy.attribute:
        return node.attrib.get(strategy.attribute)
    return node.xpath("string(.)").get()


def _resolve_xpath(strategy: SelectorStrategy, scope: Selector) -> str | None:
    nodes = scope.xpath(strategy.selector)
    if not nodes:
        return None
    node = nodes[0]
    if strategy.attribute:
        return node.attrib.get(strategy.attribute)
    text = node.xpath("string(.)").get()
    if text is None or not text.strip():
        text = node.get()
    return text


def _resolve_regex(strategy: SelectorStrategy, page: ParsedPage) -> str | None:
    match = re.search(strategy.selector, page.text)
    if match is None:
        return None
    if match.groups():
        return match.group(1)
    return match.group(0)


def _resolve_plugin(
    strategy: SelectorStrategy,
    page: ParsedPage,
    item_scope: Selector | None,
    item_json: dict[str, Any] | None,
    plugins: PluginRegistry | None,
) -> str | None:
    if plugins is None:
        return None
    plugin = plugins.get_for_strategy(strategy.selector)
    if plugin is None:
        return None
    return plugin.extract_field(strategy, page, item_scope, item_json)
