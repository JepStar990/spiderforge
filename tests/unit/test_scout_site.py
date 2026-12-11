"""Scouter helpers: URL harvesting and product-page evidence extraction."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))

from scout_site import (
    api_evidence,
    config_yaml,
    config_yaml_api,
    derive_api_template,
    find_category_links,
    find_product_links,
    jsonld_product_urls,
    merge_evidence,
    product_evidence,
    product_score,
    same_site,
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

    def test_www_variant_links_count_as_same_site(self) -> None:
        html = """<html><body>
        <a href="/products/rug">rug</a>
        <a href="https://www.shop.example.com/products/lamp">lamp</a>
        <a href="https://other.example.com/products/stolen">stolen</a>
        </body></html>"""
        links = find_product_links(html, "https://shop.example.com")
        assert links == [
            "https://shop.example.com/products/rug",
            "https://www.shop.example.com/products/lamp",
        ]

    def test_clean_shop_slugs_are_product_links(self) -> None:
        html = """<html><body>
        <a href="/shop-iphone-18-pro">Phone</a>
        <a href="/ipad/shop-ipad-air">Tablet</a>
        <a href="/shop">Shop root</a>
        <a href="/shop-by-brand">Listing</a>
        </body></html>"""
        links = find_product_links(html, "https://shop.example.com")
        assert links == [
            "https://shop.example.com/shop-iphone-18-pro",
            "https://shop.example.com/ipad/shop-ipad-air",
            "https://shop.example.com/shop-by-brand",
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

    def test_zero_price_is_not_evidence(self) -> None:
        # B2B walls emit "0" — a required price field built from it would
        # quarantine every batch (the bradlows failure mode).
        evidence = {"jsonld_name": "X", "jsonld_price": "0", "jsonld_image": None,
                    "jsonld_availability": None, "h1": None, "og_title": None, "og_image": None}
        text = config_yaml(
            "shop", "shop.example.com", evidence, ["https://x.example.com/p"], [], False
        )
        assert "price_cents" not in text

    def test_robots_stance_flips_respect_flag(self) -> None:
        evidence = {"jsonld_name": "X", "jsonld_price": "10", "jsonld_image": None,
                    "jsonld_availability": None, "h1": None, "og_title": None, "og_image": None}
        text = config_yaml("shop", "shop.example.com", evidence,
                           ["https://x.example.com/p"], [], robots_disallows=True)
        assert "respect_robots: false" in text


class TestApiSourceScout:
    def test_derive_template_from_page_and_api_urls(self) -> None:
        template, id_regex = derive_api_template(
            "https://shop.example.com/socks/PLID211",
            "https://api.shop.example.com/products/PLID211/details",
        )
        assert template == "https://api.shop.example.com/products/{id}/details"
        import re

        match = re.search(id_regex, "https://shop.example.com/socks/PLID211")
        assert match is not None and match.group(1) == "PLID211"

        # No shared token: cannot derive, must not guess.
        assert (
            derive_api_template(
                "https://shop.example.com/category",
                "https://api.shop.example.com/products/42",
            )
            is None
        )

    def test_chat_widget_xhr_never_becomes_an_api_config(self) -> None:
        """The clicks false positive: a freshchat webchat config call on a
        third-party host shared the token 'clicks' (a path prefix, not a
        product id) and its 'title' field passed as name evidence."""
        page_url = (
            "https://clicks.co.za/clicks/incontinence-slips-extra-large-28s/p/298878"
        )
        chat_api = (
            "https://clicks-group.freshchat.com/app/services/app/webchat/"
            "b35889da-0621-4f32-bae3-8c7b58ea1959/config?domain=abc"
        )
        # 'clicks' is digit-less and short; '298878' is not in the widget URL.
        assert derive_api_template(page_url, chat_api) is None
        # A widget payload carries no product evidence.
        assert api_evidence({"title": "Chat with us"}) == {}

    def test_api_evidence_keeps_only_verified_paths(self) -> None:
        obj = {
            "product": {
                "name": "API Lamp",
                "price": {"amount": "1299.00"},
                "image": "https://cdn.example.com/x.png",
            }
        }
        assert api_evidence(obj) == {
            "name": "product.name",
            "price": "product.price.amount",
            "image": "product.image",
        }
        assert api_evidence({"foo": "bar"}) == {}

    def test_api_config_emits_api_block_and_json_fields(self) -> None:
        text = config_yaml_api(
            "api-shop",
            "shop.example.com",
            ["https://shop.example.com/p/42"],
            [],
            False,
            {
                "product_url_template": "https://api.shop.example.com/products/{id}",
                "id_regex": "/p/([0-9]+)",
            },
            {"name": "product.name", "price": "product.price.amount"},
        )
        assert "api:" in text
        assert "product_url_template: https://api.shop.example.com/products/{id}" in text
        assert "kind: json" in text
        assert "name: price_cents" in text
        assert "name: image" not in text  # no image evidence -> no image field


class TestSameSite:
    def test_exact_host_and_subdomain(self) -> None:
        origin = "https://www.istore.co.za"
        assert same_site("https://www.istore.co.za/shop-x", origin)
        assert same_site("https://deals.istore.co.za/shop-y", origin)

    def test_sister_property_and_other_domains_are_off_site(self) -> None:
        origin = "https://www.istore.co.za"
        assert not same_site("https://istorepreowned.co.za/mac", origin)
        assert not same_site("https://istore.co.za.evil.com/x", origin)
        assert not same_site("https://istore.co.za@evil.com/x", origin)

    def test_relative_urls_are_off_site(self) -> None:
        assert not same_site("/shop-x", "https://www.istore.co.za")


class TestJsonldProductUrls:
    CATEGORY_HTML = """
    <html><body>
    <script type="application/ld+json">
    {"@type": "WebSite", "name": "Shop"}
    </script>
    <script type="application/ld+json">
    [{"@type": "Product", "name": "Mac mini M6",
      "url": "https://www.shop.example.com/shop-mac-mini-m6",
      "offers": {"price": "17999"}},
     {"@type": "Product", "name": "Foreign",
      "url": "https://elsewhere.example.com/p"},
     {"@type": "BreadcrumbList", "url": "https://www.shop.example.com/about"}]
    </script>
    </body></html>
    """

    def test_harvests_same_site_product_urls(self) -> None:
        urls = jsonld_product_urls(self.CATEGORY_HTML, "https://www.shop.example.com")
        assert urls == ["https://www.shop.example.com/shop-mac-mini-m6"]

    def test_no_product_graph_yields_nothing(self) -> None:
        assert jsonld_product_urls("<html></html>", "https://www.shop.example.com") == []


class TestCategoryTraversal:
    def test_slug_fallback_covers_plain_nav_slugs(self) -> None:
        html = """<html><body>
        <a href="/mac">Mac</a>
        <a href="/iphone">iPhone</a>
        <a href="/login">Login</a>
        <a href="/about">About</a>
        <a href="/shop/shoes">Shoes</a>
        </body></html>"""
        links = find_category_links(html, "https://shop.example.com")
        # Strong category matches first, then the slug fallback.
        assert links == [
            "https://shop.example.com/shop/shoes",
            "https://shop.example.com/mac",
            "https://shop.example.com/iphone",
        ]

    def test_slug_fallback_skips_assets_and_utility_paths(self) -> None:
        html = """<html><body>
        <a href="/styles.css">css</a>
        <a href="/news">News</a>
        <a href="/checkout">Checkout</a>
        <a href="/contact">Contact</a>
        </body></html>"""
        assert find_category_links(html, "https://shop.example.com") == []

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
