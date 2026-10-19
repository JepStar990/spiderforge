"""Extraction engine: strategy chains, fallbacks, items, provenance."""

from __future__ import annotations

from pathlib import Path

from spiderforge.contracts.models import SiteConfig
from spiderforge.extraction import ExtractionEngine

FIXTURES = Path(__file__).parent.parent / "fixtures" / "html"


def load(name: str) -> bytes:
    return (FIXTURES / name).read_bytes()


def config(**overrides: object) -> SiteConfig:
    base: dict[str, object] = {
        "slug": "demo",
        "name": "Demo",
        "base_url": "https://demo.example.com",
        "urls": ["https://demo.example.com/a"],
        "fields": [
            {
                "name": "title",
                "type": "str",
                "required": True,
                "strategies": [
                    {"kind": "jsonld", "selector": "graph[?type=='Article'].headline | [0]"},
                    {"kind": "css", "selector": "article h1"},
                ],
            },
            {
                "name": "published_at",
                "type": "datetime",
                "required": True,
                "strategies": [
                    {"kind": "jsonld", "selector": "graph[?type=='Article'].datePublished | [0]"},
                    {"kind": "attribute", "selector": "time", "attribute": "datetime"},
                ],
            },
        ],
    }
    base.update(overrides)
    return SiteConfig.model_validate(base)


class TestEngineChain:
    async def test_first_strategy_wins_and_provenance_recorded(self) -> None:
        engine = ExtractionEngine()
        result = await engine.extract(load("blog_article.html"), config())
        assert len(result.items) == 1
        item = result.items[0]
        assert item.payload["title"] == "Incremental Crawling Done Right"
        assert item.field_sources["title"].startswith("jsonld:")
        assert item.field_sources["published_at"].startswith("jsonld:")

    async def test_fallback_chain_after_jsonld_removed(self) -> None:
        """JSON-LD gone -> the css fallback must take over (no code change)."""
        cfg = config()
        engine = ExtractionEngine()
        html = load("blog_article.html").replace(b"application/ld+json", b"x-broken")
        result = await engine.extract(html, cfg)
        item = result.items[0]
        assert item.payload["title"] == "Incremental Crawling Done Right"
        assert item.field_sources["title"].startswith("css:")

    async def test_all_strategies_fail_marks_required_missing(self) -> None:
        engine = ExtractionEngine()
        result = await engine.extract(load("broken_page.html"), config())
        item = result.items[0]
        assert "title" not in item.payload  # required + missing -> absent
        assert item.field_sources == {}

    async def test_non_required_field_uses_default(self) -> None:
        cfg = config(
            fields=[
                {
                    "name": "title",
                    "type": "str",
                    "strategies": [{"kind": "css", "selector": "article h1"}],
                },
                {
                    "name": "rating",
                    "type": "float",
                    "required": False,
                    "default": 0.0,
                    "strategies": [{"kind": "css", "selector": ".no-such-class"}],
                },
            ]
        )
        engine = ExtractionEngine()
        result = await engine.extract(load("blog_article.html"), cfg)
        assert result.items[0].payload["rating"] == 0.0
        assert result.items[0].field_sources["rating"] == "default"

    async def test_coercion_failure_counts_as_strategy_failure(self) -> None:
        """A value that cannot become its declared type must not ship."""
        cfg = config(
            fields=[
                {
                    "name": "price",
                    "type": "price_cents",
                    "required": True,
                    "strategies": [{"kind": "css", "selector": ".content"}],
                }
            ]
        )
        engine = ExtractionEngine()
        result = await engine.extract(load("blog_article.html"), cfg)
        assert "price" not in result.items[0].payload


class TestItems:
    async def test_css_item_list(self) -> None:
        cfg = config(
            items={"kind": "css", "selector": ".product"},
            fields=[
                {
                    "name": "name",
                    "type": "str",
                    "strategies": [{"kind": "css", "selector": ".name"}],
                },
                {
                    "name": "price",
                    "type": "price_cents",
                    "strategies": [
                        {"kind": "css", "selector": ".price"},
                    ],
                },
            ],
        )
        engine = ExtractionEngine()
        result = await engine.extract(load("product_list.html"), cfg)
        assert len(result.items) == 3
        assert result.items[0].payload["name"] == "Copper Widget"
        assert result.items[2].payload["price"] == 123456  # "$1,234.56"

    async def test_item_scoped_selectors(self) -> None:
        """Fields must resolve within their item scope, not the whole page."""
        cfg = config(
            items={"kind": "css", "selector": ".product"},
            fields=[
                {
                    "name": "id",
                    "type": "str",
                    "strategies": [{"kind": "attribute", "selector": "data-id"}],
                }
            ],
        )
        engine = ExtractionEngine()
        result = await engine.extract(load("product_list.html"), cfg)
        ids = [i.payload["id"] for i in result.items]
        assert ids == ["p-1", "p-2", "p-3"]

    async def test_jsonld_item_list(self) -> None:
        html = b"""
        <script type="application/ld+json">
        {"@context": "https://schema.org", "@graph": [
          {"@type": "ItemList", "itemListElement": [
            {"name": "First", "sku": "s-1"},
            {"name": "Second", "sku": "s-2"}
          ]}
        ]}
        </script>"""
        cfg = config(
            items={"kind": "jsonld", "selector": "graph[?type=='ItemList'].itemListElement | [0]"},
            fields=[
                {
                    "name": "name",
                    "type": "str",
                    "strategies": [{"kind": "jsonld", "selector": "name"}],
                },
                {
                    "name": "sku",
                    "type": "str",
                    "strategies": [{"kind": "jsonld", "selector": "sku"}],
                },
            ],
        )
        engine = ExtractionEngine()
        result = await engine.extract(html, cfg)
        assert [i.payload["name"] for i in result.items] == ["First", "Second"]
        assert [i.payload["sku"] for i in result.items] == ["s-1", "s-2"]
