"""Scouter helpers: URL harvesting and product-page evidence extraction."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))

from scout_site import (
    config_yaml,
    find_category_links,
    find_product_links,
    merge_evidence,
    product_evidence,
    product_score,
)

SHOP_HTML = """
<html><body>
<a href="/products/rug">rug</a>
<a href="/products/lamp">lamp</a>
<a href="https://shop.example.com/item/chair">chair</a>
<a href="https://other.example.com/products/stolen">stolen</a>
<a href="/about">about</a>
</body></html>
"""

PRODUCT_HTML = """
<html><head>
<title>Nice Lamp</title>
<meta property="og:title" content="Nice Lamp">
<meta property="og:image" content="https://shop.example.com/img/lamp.jpg">
<script type="application/ld+json">
{"@type": "Product", "name": "Nice Lamp", "image": "https://shop.example.com/img/lamp.jpg",
 "offers": [{"@type": "Offer", "price": "1299.00", "priceCurrency": "ZAR",
             "availability": "https://schema.org/InStock"}]}
</script>
</head><body><h1>Nice Lamp</h1></body></html>
"""


class TestFindProductLinks:
    def test_same_domain_only(self) -> None:
        links = find_product_links(SHOP_HTML, "https://shop.example.com")
        assert links == [
            "https://shop.example.com/products/rug",
            "https://shop.example.com/products/lamp",
            "https://shop.example.com/item/chair",
        ]


class TestProductEvidence:
    def test_extracts_jsonld_and_fallbacks(self) -> None:
        evidence = product_evidence(PRODUCT_HTML)
        assert evidence["jsonld_name"] == "Nice Lamp"
        assert evidence["jsonld_price"] == "1299.00"
        assert evidence["jsonld_availability"].endswith("InStock")
        assert evidence["h1"] == "Nice Lamp"
        assert evidence["og_image"] == "https://shop.example.com/img/lamp.jpg"

    def test_empty_page_yields_nothing(self) -> None:
        assert product_evidence("<html></html>")["h1"] is None

    def test_merge_prefers_static(self) -> None:
        static = {"h1": "Static", "jsonld_name": None}
        rendered = {"h1": "Rendered", "jsonld_name": "Rendered-Name"}
        merged = merge_evidence(static, rendered)
        assert merged["h1"] == "Static"
        assert merged["jsonld_name"] == "Rendered-Name"


class TestConfigYaml:
    def test_fields_only_for_observed_evidence(self) -> None:
        evidence = product_evidence(PRODUCT_HTML)
        text = config_yaml(
            "shop", "shop.example.com", evidence,
            ["https://shop.example.com/products/rug"], [], False,
        )
        assert "name: name" in text
        assert "name: price_cents" in text  # clean digits price -> required field
        assert "name: image" in text

    def test_no_price_field_without_clean_price(self) -> None:
        evidence = {"jsonld_name": "X", "jsonld_price": "R 8 junk", "jsonld_image": None,
                    "jsonld_availability": None, "h1": "X", "og_title": None, "og_image": None}
        text = config_yaml(
            "shop", "shop.example.com", evidence, ["https://x.example.com/p"], [], False
        )
        assert "price_cents" not in text  # dirty price must never become a field

    def test_robots_stance_flips_respect_flag(self) -> None:
        evidence = {"jsonld_name": "X", "jsonld_price": "10", "jsonld_image": None,
                    "jsonld_availability": None, "h1": None, "og_title": None, "og_image": None}
        text = config_yaml("shop", "shop.example.com", evidence,
                           ["https://x.example.com/p"], [], robots_disallows=True)
        assert "respect_robots: false" in text


class TestCategoryTraversal:
    def test_find_category_links(self) -> None:
        html = """<html><body>
        <a href="/collections/men">Men</a>
        <a href="/shop/shoes">Shoes</a>
        <a href="/products/some-product">Product</a>
        <a href="/about">About</a>
        </body></html>"""
        links = find_category_links(html, "https://shop.example.com")
        assert links == [
            "https://shop.example.com/collections/men",
            "https://shop.example.com/shop/shoes",
            "https://shop.example.com/products/some-product",
        ]

    def test_product_score_ranks_skus_first(self) -> None:
        sku = "https://x.example.com/products/sneaker-sku-12345678"
        plain = "https://x.example.com/products/denim"
        assert product_score(sku) > product_score(plain)
