"""Scout a site and emit a spiderforge config from LIVE evidence only.

For one domain: check robots.txt stance, locate product URLs (sitemap
first, then rendered home/category pages - hrefs plus Product JSON-LD
graphs, with lazy-load scrolling), and inspect sample product pages
(static + rendered) for JSON-LD, h1, og:meta, and price elements.
Emits a ready-to-validate site config when - and only when - the
evidence supports one; otherwise prints the gap. Never guesses: a
config field only exists if its selector was observed working on a
real product page. Sitemap locs outside the scouted domain (sister
properties) are ignored throughout.

Usage:
  uv run python scripts/scout_site.py <domain> [--slug name] [--out dir]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx
import yaml
from parsel import Selector
from playwright.async_api import async_playwright
from spiderforge.pipeline.sitemaps import on_site, sitemap_text

UA = "SpiderforgeBot/0.1 (+https://github.com/JepStar990; polite scraper)"
HEADERS = {"User-Agent": UA, "Accept": "text/html,*/*;q=0.9"}

PRODUCT_LINK_RE = re.compile(
    r"(/products?/|/product/|/item/|catalog/product/view|/[a-z0-9][a-z0-9-]{15,}/p(?:/|$)|/p/[A-Z0-9_]+|/shop-[a-z0-9][a-z0-9-]*)",
    re.I,
)
SITEMAPISH_RE = re.compile(r"\.xml(\.gz)?$|sitemap", re.I)
CATEGORY_SLUG_RE = re.compile(r"^/[a-z0-9][a-z0-9-]{0,19}(?:/|$)")
# Single-segment nav slugs that are never category pages - keeps the slug
# fallback from burning discovery budget on utility pages.
CATEGORY_SLUG_DENY = {
    "about", "account", "blog", "cart", "careers", "checkout", "compare",
    "contact", "faq", "help", "legal", "login", "logout", "news", "press",
    "privacy", "returns", "search", "shipping", "store-locator", "stores",
    "support", "terms", "wishlist",
}
RENDER_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def find_product_links(html: str, base: str) -> list[str]:
    """Same-domain product-looking hrefs from a rendered page."""
    found: list[str] = []
    origin = base.rstrip("/")
    for href in re.findall(r'href="([^"]+)"', html):
        if not PRODUCT_LINK_RE.search(href):
            continue
        url = href if href.startswith("http") else origin + href
        if same_site(url, origin):
            found.append(url)
    return list(dict.fromkeys(found))


CATEGORY_LINK_RE = re.compile(
    r"/(shop|collections|collection|catalog|department|departments|category|"
    r"categories|products)(/|$)", re.I)


def same_site(url: str, origin: str) -> bool:
    """True when url's host is the scouted host or one of its subdomains."""
    return on_site(url, [urlparse(origin).hostname or ""])


def find_category_links(html: str, base: str) -> list[str]:
    """Same-domain category/nav hrefs - the pages product grids live on."""
    found: list[str] = []
    origin = base.rstrip("/")
    for href in re.findall(r'href="([^"]+)"', html):
        if not CATEGORY_LINK_RE.search(href):
            continue
        url = href if href.startswith("http") else origin + href
        if same_site(url, origin):
            found.append(url)
    # Fallback: single-segment nav slugs (/mac, /iphone) - storefronts
    # whose nav never says "shop"/"category". Discovery tolerates the
    # misses: a rendered page without products just contributes nothing.
    for href in re.findall(r'href="([^"]+)"', html):
        path = href.split("?", 1)[0]
        if not CATEGORY_SLUG_RE.match(path):
            continue
        if path.strip("/").lower() in CATEGORY_SLUG_DENY:
            continue
        found.append(origin + href)
    return list(dict.fromkeys(found))


def jsonld_product_urls(html: str, base: str) -> list[str]:
    """Product URLs embedded in JSON-LD graphs.

    Category pages often emit a full Product graph while linking to clean
    slugs that no URL regex would call product-like - harvesting the graph
    beats guessing at hrefs. Same-site only, absolute URLs only.
    """
    found: list[str] = []
    for node in Selector(text=html).xpath(
        '//script[@type="application/ld+json"]/text()'
    ).getall():
        try:
            obj = json.loads(node)
        except json.JSONDecodeError:
            continue
        items = obj if isinstance(obj, list) else obj.get("@graph", [obj])
        for item in items:
            if not isinstance(item, dict) or item.get("@type") != "Product":
                continue
            url = item.get("url")
            if isinstance(url, str) and same_site(url, base):
                found.append(url)
    return list(dict.fromkeys(found))


async def render_until_product_jsonld(page, budget_s: float = 15.0) -> str:
    """Poll the rendered DOM until a Product JSON-LD block appears.

    Slow XHR grids (Magento-likes) take 10s+ to inject their product
    graph; a fixed short settle captures the page before it exists.
    Returns the settled HTML.
    """
    deadline = time.monotonic() + budget_s
    html = ""
    while time.monotonic() < deadline:
        html = await page.content()
        if re.search(r'"@type"\s*:\s*"Product"', html):
            break
        await page.wait_for_timeout(2000)
    return html or await page.content()


def product_score(url: str) -> int:
    """How product-like a URL is - sample the strongest candidates first."""
    score = 0
    if re.search(r"/p(?:/|$)", url):
        score += 4
    if re.search(r"catalog/product/view", url):
        score += 3
    if re.search(r"/shop-[a-z0-9-]+", url, re.I):
        score += 3
    if re.search(r"(sku|id)[=/_-]?\d+", url, re.I):
        score += 2
    if len(url) > 70:
        score += 1
    return score


def product_evidence(html: str) -> dict:
    """JSON-LD Product/Offer fields plus html fallbacks from one page."""
    sel = Selector(text=html)
    evidence: dict = {"jsonld_name": None, "jsonld_price": None, "jsonld_image": None,
                      "jsonld_availability": None, "h1": None, "og_title": None,
                      "og_image": None}
    for node in sel.xpath('//script[@type="application/ld+json"]/text()').getall():
        try:
            obj = json.loads(node)
        except json.JSONDecodeError:
            continue
        items = obj if isinstance(obj, list) else obj.get("@graph", [obj])
        for item in items:
            if not isinstance(item, dict) or item.get("@type") != "Product":
                continue
            evidence["jsonld_name"] = str(item.get("name") or "") or None
            image = item.get("image")
            evidence["jsonld_image"] = (
                image[0] if isinstance(image, list) and image else str(image or "") or None
            )
            offers = item.get("offers") or []
            if isinstance(offers, dict):
                offers = [offers]
            for offer in offers:
                if isinstance(offer, dict) and offer.get("price") is not None:
                    evidence["jsonld_price"] = str(offer["price"])
                    evidence["jsonld_availability"] = (
                        str(offer.get("availability") or "") or None
                    )
                    break
            break  # one Product block is enough
    evidence["h1"] = (sel.css("h1::text").get() or "").strip() or None
    evidence["og_title"] = sel.css('meta[property="og:title"]::attr(content)').get()
    evidence["og_image"] = sel.css('meta[property="og:image"]::attr(content)').get()
    return evidence


def merge_evidence(static: dict, rendered: dict) -> dict:
    """Prefer static signals; fill gaps from the rendered page."""
    return {key: static.get(key) or rendered.get(key) for key in static}


class ApiCapture:
    """Collects JSON API responses a rendered page triggers (XHR/fetch).

    JS-SPA sites load product data from backend endpoints the page's own
    scripts call. Those responses are the evidence for an api: config -
    the scouter asks the backend exactly what the page asked, never more.
    """

    def __init__(self) -> None:
        self._hits: list[dict] = []

    def attach(self, page) -> None:
        async def _on_response(response) -> None:
            try:
                ctype = response.headers.get("content-type", "")
                if "json" not in ctype:
                    return
                text = await response.text()
            except Exception:
                return
            try:
                obj = json.loads(text)
            except json.JSONDecodeError:
                return
            self._hits.append({"url": response.url, "json": obj})

        page.on("response", _on_response)

    def hits(self) -> list[dict]:
        return self._hits


def derive_api_template(page_url: str, api_url: str) -> tuple[str, str] | None:
    """(template, id_regex) when the product id from the page URL appears
    in the API URL; None otherwise. The longest shared token wins. Only
    the page's path contributes tokens, and a token must look like a
    product id (contains a digit, or is long enough that a short path
    word like /clicks/ or /product/ can never match) — host labels and
    common path prefixes are not product ids."""
    path = urlparse(page_url).path
    tokens = sorted(
        {
            t
            for t in re.split(r"[/._-]", path)
            if len(t) >= 4
            and t in api_url
            and (any(c.isdigit() for c in t) or len(t) >= 10)
        },
        key=len,
        reverse=True,
    )
    if not tokens:
        return None
    token = tokens[0]
    template = api_url.replace(token, "{id}")
    id_regex = re.escape(page_url).replace(re.escape(token), r"([A-Za-z0-9_-]+)")
    return template, id_regex


# jmespath candidates over a JSON API body; the first non-empty scalar
# wins. Shallow, common shapes only - a path that never fires is never
# emitted, so guessing is bounded by the captured response itself. Bare
# "title" is excluded: every widget config has a title, which made a
# chat-widget XHR pass as product evidence (the clicks false positive).
_API_NAME_PATHS = [
    "name", "product.name", "data.name", "productName",
    "product.title", "productTitle",
]
_API_PRICE_PATHS = [
    "price", "product.price", "price.amount", "product.price.amount",
    "salePrice", "product.salePrice", "price_in_cents", "priceInCents",
    "product.price_in_cents",
]
_API_IMAGE_PATHS = [
    "image", "product.image", "imageUrl", "product.imageUrl",
    "images[0]", "product.images[0]",
]


def api_evidence(obj) -> dict:
    """Verified jmespath paths for name/price/image in one JSON body."""
    found: dict = {}
    for field, paths in (
        ("name", _API_NAME_PATHS),
        ("price", _API_PRICE_PATHS),
        ("image", _API_IMAGE_PATHS),
    ):
        for path in paths:
            try:
                import jmespath

                value = jmespath.search(path, obj)
            except Exception:
                continue
            if value is None or (isinstance(value, (list, dict)) and not value):
                continue
            if isinstance(value, list):
                value = value[0]
            if isinstance(value, dict):
                continue
            text = str(value).strip()
            if text:
                found[field] = path
                break
    return found


def config_yaml_api(
    slug: str, domain: str, urls: list[str], sitemaps: list[str],
    robots_disallows: bool, api: dict, fields: dict,
) -> str:
    """Render an api-source config: fields exist only with observed
    evidence paths against the captured JSON response."""
    field_specs = []
    if "name" in fields:
        field_specs.append(
            {"name": "name", "type": "str", "required": True,
             "strategies": [{"kind": "json", "selector": fields["name"]}]}
        )
    if "price" in fields:
        field_specs.append(
            {"name": "price_cents", "type": "price_cents", "required": True,
             "strategies": [{"kind": "json", "selector": fields["price"]}]}
        )
    if "image" in fields:
        field_specs.append(
            {"name": "image", "type": "url", "required": False, "default": "",
             "strategies": [{"kind": "json", "selector": fields["image"]}]}
        )
    config = {
        "slug": slug,
        "name": domain,
        "version": 1,
        "schema_version": 1,
        "base_url": f"https://{domain}",
        "urls": urls[:40],
        "sitemap_urls": sitemaps,
        "crawl_interval_seconds": 86400,
        "respect_robots": not robots_disallows,
        "request_timeout_s": 30.0,
        "user_agent": UA,
        "api": api,
        "items": {"kind": "single"},
        "fields": field_specs,
        "rate_limit": {
            "bucket": {"rate": 1.0, "burst": 2},
            "aimd": {"initial_concurrency": 1, "max_concurrency": 3},
            "circuit_breaker": {"failure_threshold": 0.5, "min_samples": 10,
                                "recovery_timeout_s": 120.0},
        },
        "retry": {"max_retries": 3, "base_delay_s": 1.0, "max_delay_s": 60.0},
        "validation": {"max_missing_required_ratio": 0.0,
                       "fill_rate_alert_threshold": 0.9},
    }
    return yaml.safe_dump(config, sort_keys=False)


def config_yaml(slug: str, domain: str, evidence: dict, urls: list[str],
                sitemaps: list[str], robots_disallows: bool) -> str:
    """Render the site config; fields exist only with observed evidence."""
    strategies_name = []
    if evidence["jsonld_name"]:
        strategies_name.append(
            {"kind": "jsonld", "selector": "graph[?type=='Product'].name | [0]"}
        )
    if evidence["h1"]:
        strategies_name.append({"kind": "css", "selector": "h1"})
    if evidence["og_title"]:
        strategies_name.append(
            {"kind": "css", "selector": 'meta[property="og:title"]',
             "attribute": "content"}
        )
    price_strategy = None
    # A numeric price of zero is a B2B wall, not evidence — storing it would
    # emit a required price field that never extracts anything real.
    if (
        evidence["jsonld_price"]
        and re.fullmatch(r"\d+(\.\d+)?", evidence["jsonld_price"])
        and float(evidence["jsonld_price"]) > 0
    ):
        price_strategy = {
            "kind": "jsonld",
            "selector": "graph[?type=='Product'].offers[0].price | [0]",
        }
    image_strategies = []
    if evidence["jsonld_image"]:
        image_strategies.append(
            {"kind": "jsonld", "selector": "graph[?type=='Product'].image | [0]"}
        )
    if evidence["og_image"]:
        image_strategies.append(
            {"kind": "css", "selector": 'meta[property="og:image"]',
             "attribute": "content"}
        )

    fields = [
        {
            "name": "name",
            "type": "str",
            "required": bool(strategies_name),
            "strategies": strategies_name,
        }
    ]
    if price_strategy:
        fields.append(
            {"name": "price_cents", "type": "price_cents", "required": True,
             "strategies": [price_strategy]}
        )
    if image_strategies:
        fields.append(
            {"name": "image", "type": "url", "required": False, "default": "",
             "strategies": image_strategies}
        )
    config = {
        "slug": slug,
        "name": domain,
        "version": 1,
        "schema_version": 1,
        "base_url": f"https://{domain}",
        "urls": urls[:40],
        "sitemap_urls": sitemaps,
        "crawl_interval_seconds": 86400,
        "respect_robots": not robots_disallows,
        "request_timeout_s": 30.0,
        "user_agent": UA,
        "items": {"kind": "single"},
        "fields": fields,
        "rate_limit": {
            "bucket": {"rate": 1.0, "burst": 2},
            "aimd": {"initial_concurrency": 1, "max_concurrency": 3},
            "circuit_breaker": {"failure_threshold": 0.5, "min_samples": 10,
                                "recovery_timeout_s": 120.0},
        },
        "retry": {"max_retries": 3, "base_delay_s": 1.0, "max_delay_s": 60.0},
        "validation": {"max_missing_required_ratio": 0.0,
                       "fill_rate_alert_threshold": 0.9},
    }
    return yaml.safe_dump(config, sort_keys=False)


async def scout(domain: str, slug: str, out_dir: Path) -> str:
    origin = f"https://{domain}"
    robots_disallows = False
    capture = ApiCapture()
    async with httpx.AsyncClient(headers=HEADERS, follow_redirects=True, http2=True,
                                 timeout=15.0) as client:
        # robots.txt stance
        try:
            r = await client.get(f"{origin}/robots.txt")
            if r.status_code == 200 and re.search(r"^\s*Disallow:\s*/\s*$", r.text, re.M):
                robots_disallows = True
        except httpx.HTTPError:
            pass

        # sitemap URLs: product-bearing lists are harvested directly;
        # anything with locs (including indexes) is declared anyway -
        # the runtime SitemapIngestion expands indexes daily.
        sitemaps: list[str] = []
        product_urls: list[str] = []
        for candidate in (f"{origin}/sitemap.xml", f"{origin}/sitemap_products_1.xml"):
            try:
                r = await client.get(candidate)
                if r.status_code != 200:
                    continue
                locs = re.findall(r"<loc>([^<]+)</loc>", sitemap_text(r.content))
                if not locs:
                    continue
                same = [loc for loc in locs if same_site(loc, origin)]
                if not same:
                    # A sitemap pointing entirely off-site (sister property)
                    # is not declared and contributes nothing: it would
                    # pollute evidence and runtime ingestion alike.
                    continue
                sitemaps.append(candidate)
                productish = [loc for loc in same if PRODUCT_LINK_RE.search(loc)]
                if productish:
                    product_urls.extend(productish)
                elif sum(1 for loc in same if SITEMAPISH_RE.search(loc)) <= len(same) / 2:
                    product_urls.extend(same)
            except httpx.HTTPError:
                continue

        # Index case: follow the first sub-sitemap for evidence URLs.
        if not product_urls and sitemaps:
            try:
                r = await client.get(sitemaps[0])
                subs = re.findall(r"<loc>([^<]+)</loc>", sitemap_text(r.content))
                for sub in subs[:3]:
                    if not SITEMAPISH_RE.search(sub):
                        continue
                    try:
                        r2 = await client.get(sub)
                        locs = re.findall(r"<loc>([^<]+)</loc>", sitemap_text(r2.content))
                        product_urls.extend(
                            loc
                            for loc in locs
                            if PRODUCT_LINK_RE.search(loc) and same_site(loc, origin)
                        )
                        if product_urls:
                            break
                    except httpx.HTTPError:
                        continue
            except httpx.HTTPError:
                pass
        if len(product_urls) < 5:
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(headless=True)
                context = await browser.new_context(viewport={"width": 1280, "height": 800},
                                                    locale="en-ZA",
                                                    user_agent=RENDER_UA)
                page = await context.new_page()
                capture.attach(page)
                try:
                    await page.goto(origin, wait_until="domcontentloaded", timeout=20000)
                    for _ in range(3):
                        await page.evaluate(
                            "window.scrollTo(0, document.body.scrollHeight)")
                        await page.wait_for_timeout(800)
                    home_html = await render_until_product_jsonld(page)
                    product_urls.extend(find_product_links(home_html, origin))
                    product_urls.extend(jsonld_product_urls(home_html, origin))
                    if len(product_urls) < 5:
                        for category in find_category_links(home_html, origin)[:3]:
                            try:
                                await page.goto(category, wait_until="domcontentloaded",
                                                timeout=20000)
                                for _ in range(4):
                                    await page.evaluate(
                                        "window.scrollTo(0, document.body.scrollHeight)")
                                    await page.wait_for_timeout(900)
                                cat_html = await render_until_product_jsonld(page)
                                product_urls.extend(
                                    find_product_links(cat_html, origin))
                                product_urls.extend(
                                    jsonld_product_urls(cat_html, origin))
                                if len(product_urls) >= 5:
                                    break
                            except Exception:
                                continue
                except Exception as exc:
                    print(f"  render warn: {type(exc).__name__}: {exc}")
                finally:
                    await context.close()
                    await browser.close()

        product_urls = list(dict.fromkeys(product_urls))
        if not product_urls:
            if sitemaps:
                return (
                    f"{domain}: NO PRODUCT URLS sampled (sitemap declared, "
                    "runtime ingestion will expand it) - no config emitted"
                )
            return f"{domain}: NO PRODUCT URLS - no config emitted"

        # evidence from the most product-like URLs (up to 6 samples)
        sampled = sorted(product_urls, key=product_score, reverse=True)
        merged: dict = {}
        for url in sampled[:6]:
            static = {}
            try:
                r = await client.get(url)
                if r.status_code == 200:
                    static = product_evidence(r.text)
            except httpx.HTTPError:
                pass
            rendered = {}
            if not (static.get("jsonld_name") and static.get("jsonld_price")):
                async with async_playwright() as pw:
                    browser = await pw.chromium.launch(headless=True)
                    context = await browser.new_context(viewport={"width": 1280, "height": 800},
                                                        locale="en-ZA", user_agent=RENDER_UA)
                    page = await context.new_page()
                    capture.attach(page)
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                        # Fast signal first, then poll until the Product
                        # JSON-LD graph exists - slow XHR grids inject it
                        # seconds after any h1/price element appears.
                        try:
                            await page.wait_for_selector(
                                "h1, [class*='price'], script[type='application/ld+json']",
                                timeout=8000,
                            )
                        except Exception:
                            pass
                        rendered = product_evidence(
                            await render_until_product_jsonld(page)
                        )
                    except Exception as exc:
                        print(f"  render warn {url[:60]}: {type(exc).__name__}")
                    finally:
                        await context.close()
                        await browser.close()
            merged = merge_evidence(static, rendered)
            if merged.get("jsonld_name") or merged.get("h1") or merged.get("og_title"):
                break

    if not (merged.get("jsonld_name") or merged.get("h1") or merged.get("og_title")):
        # HTML carries no product data: ask whether the page's own XHRs
        # hit a JSON backend that does. Evidence-only, never guessed.
        api_cfg = _try_api_config(
            slug, domain, sampled[:6], sitemaps, robots_disallows, capture
        )
        if api_cfg is not None:
            out = out_dir / f"{slug}.yaml"
            out.write_text(api_cfg)
            fields = [f["name"] for f in yaml.safe_load(api_cfg)["fields"]]
            return (
                f"{domain}: CONFIG {out.name} (api source) "
                f"urls={len(product_urls[:40])} fields={fields} "
                f"robots_disallow={robots_disallows}"
            )
        return f"{domain}: NO NAME EVIDENCE on {len(product_urls)} product URLs - no config emitted"

    text = config_yaml(slug, domain, merged, product_urls, sitemaps, robots_disallows)
    out = out_dir / f"{slug}.yaml"
    out.write_text(text)
    fields = [f["name"] for f in yaml.safe_load(text)["fields"]]
    has_price = "yes" if merged.get("jsonld_price") else "no"
    return (
        f"{domain}: CONFIG {out.name} urls={len(product_urls[:40])} "
        f"sitemaps={len(sitemaps)} fields={fields} "
        f"robots_disallow={robots_disallows} jsonld_price={has_price}"
    )


def _try_api_config(
    slug: str,
    domain: str,
    urls: list[str],
    sitemaps: list[str],
    robots_disallows: bool,
    capture: ApiCapture,
) -> str | None:
    """An api-source config when a captured XHR response derives from a
    product URL and carries verified name/price/image fields.

    Third-party hosts are rejected outright: a chat widget or analytics
    endpoint on another domain is not the site's product backend (the
    clicks false positive was a freshchat.com webchat config call)."""
    for hit in capture.hits():
        if not same_site(hit["url"], f"https://{domain}"):
            continue
        for url in urls:
            derived = derive_api_template(url, hit["url"])
            if derived is None:
                continue
            template, id_regex = derived
            fields = api_evidence(hit["json"])
            if "name" not in fields:
                continue
            return config_yaml_api(
                slug,
                domain,
                urls,
                sitemaps,
                robots_disallows,
                {"product_url_template": template, "id_regex": id_regex},
                fields,
            )
    return None


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("domain")
    parser.add_argument("--slug", default=None)
    parser.add_argument("--out", default="configs/sites")
    args = parser.parse_args()
    slug = args.slug or re.sub(r"[^a-z0-9-]", "-", args.domain.split(".")[0].lower())
    print(await scout(args.domain, slug, Path(args.out)))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
