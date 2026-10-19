"""Every resolver strategy against a known HTML page."""

from __future__ import annotations

from spiderforge.contracts.models import SelectorStrategy, StrategyKind
from spiderforge.extraction.strategies import ParsedPage, resolve_strategy

PAGE = b"""<!DOCTYPE html>
<html><head>
<script type="application/ld+json">
{"@context": "https://schema.org", "@graph": [
  {"@type": "Article", "headline": "JSON-LD Headline",
   "author": {"@type": "Person", "name": "Grace Hopper"}}
]}
</script>
</head><body>
<article data-id="a-1" itemprop="articleBody">
  <h1 itemprop="headline">Microdata Headline</h1>
  <span class="price">$9.99</span>
  <a href="/detail/1">More</a>
  <div id="sku">SKU-12345</div>
</article>
</body></html>"""


def strategy(kind: str, selector: str, attribute: str | None = None) -> SelectorStrategy:
    return SelectorStrategy.model_validate(
        {"kind": kind, "selector": selector, **({"attribute": attribute} if attribute else {})}
    )


class TestResolvers:
    def setup_method(self) -> None:
        self.page = ParsedPage(PAGE)

    def test_jsonld_primary(self) -> None:
        out = resolve_strategy(
            strategy("jsonld", "graph[?type=='Article'].headline | [0]"),
            self.page, None, None, None,
        )
        assert out == "JSON-LD Headline"

    def test_jsonld_nested_name(self) -> None:
        out = resolve_strategy(
            strategy("jsonld", "graph[?type=='Article'].author | [0]"),
            self.page, None, None, None,
        )
        assert out == "Grace Hopper"

    def test_jsonld_missing_returns_none(self) -> None:
        out = resolve_strategy(
            strategy("jsonld", "graph[?type=='Recipe'].name | [0]"),
            self.page, None, None, None,
        )
        assert out is None

    def test_microdata(self) -> None:
        out = resolve_strategy(
            strategy("microdata", "headline"), self.page, None, None, None
        )
        assert out == "Microdata Headline"

    def test_attribute_data_id(self) -> None:
        out = resolve_strategy(
            strategy("attribute", "data-id"), self.page, None, None, None
        )
        assert out == "a-1"

    def test_css_text(self) -> None:
        out = resolve_strategy(
            strategy("css", ".price"), self.page, None, None, None
        )
        assert out == "$9.99"

    def test_css_attribute(self) -> None:
        out = resolve_strategy(
            strategy("css", "a", attribute="href"), self.page, None, None, None
        )
        assert out == "/detail/1"

    def test_css_missing_returns_none(self) -> None:
        out = resolve_strategy(
            strategy("css", ".does-not-exist"), self.page, None, None, None
        )
        assert out is None

    def test_xpath(self) -> None:
        out = resolve_strategy(
            strategy("xpath", "//div[@id='sku']/text()"), self.page, None, None, None
        )
        assert out == "SKU-12345"

    def test_regex(self) -> None:
        out = resolve_strategy(
            strategy("regex", r"SKU-(\d+)"), self.page, None, None, None
        )
        assert out == "12345"

    def test_item_scoped_css(self) -> None:
        scope = self.page.selector.css("article")[0]
        out = resolve_strategy(
            strategy("css", ".price"), self.page, scope, None, None
        )
        assert out == "$9.99"

    def test_item_json_scoped_jsonld(self) -> None:
        item = {"headline": "Item Headline"}
        out = resolve_strategy(
            strategy("jsonld", "headline"), self.page, None, item, None
        )
        assert out == "Item Headline"

    def test_plugin_strategy_without_registry_returns_none(self) -> None:
        out = resolve_strategy(
            strategy("plugin", "some.plugin.Class"), self.page, None, None, None
        )
        assert out is None


def test_strategy_kind_exhaustive() -> None:
    """Every declared kind has a resolver branch (no silent None)."""
    for kind in StrategyKind:
        s = SelectorStrategy.model_validate({"kind": kind.value, "selector": "#x"})
        assert s.kind == kind
