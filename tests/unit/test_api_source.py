"""API-source plumbing: URL derivation and json strategy resolution."""

from __future__ import annotations

from spiderforge.contracts.models import (
    ApiSourceConfig,
    FieldSpec,
    FieldType,
    SelectorStrategy,
    SiteConfig,
    StrategyKind,
)
from spiderforge.extraction.engine import ExtractionEngine
from spiderforge.extraction.strategies import ParsedPage, resolve_strategy

API = ApiSourceConfig(
    product_url_template="https://api.shop.example.com/products/{id}/details",
    id_regex=r"/p/(\d+)",
)

PRODUCT_JSON = b"""{
  "product": {
    "id": "42",
    "name": "API Lamp",
    "price": {"amount": "1299.00", "currency": "ZAR"}
  },
  "related": [
    {"name": "API Rug"},
    {"name": "API Chair"}
  ]
}"""


def make_api_site() -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "api-shop",
            "name": "API Shop",
            "base_url": "https://shop.example.com",
            "urls": ["https://shop.example.com/p/42"],
            "fields": [
                {
                    "name": "name",
                    "type": "str",
                    "strategies": [{"kind": "json", "selector": "product.name"}],
                }
            ],
        }
    )


class TestApiUrlDerivation:
    def test_id_substituted_into_template(self) -> None:
        from spiderforge.http.api_fetcher import api_url_for

        assert (
            api_url_for("https://shop.example.com/p/42", API)
            == "https://api.shop.example.com/products/42/details"
        )

    def test_no_match_yields_none(self) -> None:
        from spiderforge.http.api_fetcher import api_url_for

        assert api_url_for("https://shop.example.com/category/lamps", API) is None

    def test_post_body_substitutes_id(self) -> None:
        from spiderforge.http.api_fetcher import api_body_for

        post = API.model_copy(update={"method": "POST", "body_template": '{"id": "{id}"}'})
        assert api_body_for("https://shop.example.com/p/42", post) == '{"id": "42"}'
        assert api_body_for("https://shop.example.com/other", post) is None


class TestJsonStrategy:
    def test_resolves_field_from_json_body(self) -> None:
        page = ParsedPage(PRODUCT_JSON)
        strategy = SelectorStrategy(kind=StrategyKind.JSON, selector="product.name")
        assert resolve_strategy(strategy, page, None, None, None) == "API Lamp"

    def test_html_page_has_no_json_space(self) -> None:
        page = ParsedPage(b"<html><body><h1>Hello</h1></body></html>")
        strategy = SelectorStrategy(kind=StrategyKind.JSON, selector="product.name")
        assert resolve_strategy(strategy, page, None, None, None) is None

    def test_engine_extracts_from_json_items_array(self) -> None:
        import asyncio

        config = SiteConfig.model_validate(
            {
                "slug": "api-shop",
                "name": "API Shop",
                "base_url": "https://shop.example.com",
                "urls": ["https://shop.example.com/p/42"],
                "items": {"kind": "json", "selector": "related"},
                "fields": [
                    {
                        "name": "name",
                        "type": "str",
                        "strategies": [{"kind": "json", "selector": "name"}],
                    }
                ],
            }
        )
        engine = ExtractionEngine()
        result = asyncio.run(engine.extract(PRODUCT_JSON, config))
        assert [item.payload["name"] for item in result.items] == ["API Rug", "API Chair"]

    def test_empty_json_items_yield_no_records(self) -> None:
        import asyncio

        config = SiteConfig.model_validate(
            {
                "slug": "api-shop",
                "name": "API Shop",
                "base_url": "https://shop.example.com",
                "urls": ["https://shop.example.com/p/42"],
                "items": {"kind": "json", "selector": "missing"},
                "fields": [
                    {
                        "name": "name",
                        "type": "str",
                        "strategies": [{"kind": "json", "selector": "name"}],
                    }
                ],
            }
        )
        engine = ExtractionEngine()
        result = asyncio.run(engine.extract(PRODUCT_JSON, config))
        assert result.items == []
