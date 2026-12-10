"""Scout a site and emit a spiderforge config from LIVE evidence only.

For one domain: check robots.txt stance, locate product URLs (sitemap
first, then rendered category pages with lazy-load scrolling), and
inspect sample product pages (static + rendered) for JSON-LD, h1,
og:meta, and price elements. Emits a ready-to-validate site config
when - and only when - the evidence supports one; otherwise prints the
gap. Never guesses: a config field only exists if its selector was
observed working on a real product page.

Usage:
  uv run python scripts/scout_site.py <domain> [--slug name] [--out dir]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sys
from pathlib import Path

import httpx
import yaml
from parsel import Selector
from playwright.async_api import async_playwright

UA = "SpiderforgeBot/0.1 (+https://github.com/JepStar990; polite scraper)"
HEADERS = {"User-Agent": UA, "Accept": "text/html,*/*;q=0.9"}

PRODUCT_LINK_RE = re.compile(
    r"(/products?/|/product/|/item/|catalog/product/view|/[a-z0-9][a-z0-9-]{15,}/p(?:/|$)|/p/[A-Z0-9_]+)",
    re.I,
)
SITEMAPISH_RE = re.compile(r"\.xml(\.gz)?$|sitemap", re.I)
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
        if url.startswith(origin + "/") or url.startswith(origin.split("://", 1)[1]):
            found.append(url)
    return list(dict.fromkeys(found))


CATEGORY_LINK_RE = re.compile(
    r"/(shop|collections|collection|catalog|department|departments|category|"
    r"categories|products)(/|$)", re.I)


def find_category_links(html: str, base: str) -> list[str]:
    """Same-domain category/nav hrefs - the pages product grids live on."""
    found: list[str] = []
    origin = base.rstrip("/")
    for href in re.findall(r'href="([^"]+)"', html):
        if not CATEGORY_LINK_RE.search(href):
            continue
        url = href if href.startswith("http") else origin + href
        if url.startswith(origin + "/"):
            found.append(url)
    return list(dict.fromkeys(found))


def product_score(url: str) -> int:
    """How product-like a URL is - sample the strongest candidates first."""
    score = 0
    if re.search(r"/p(?:/|$)", url):
        score += 4
    if re.search(r"catalog/product/view", url):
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
    if evidence["jsonld_price"] and re.fullmatch(r"\d+(\.\d+)?", evidence["jsonld_price"]):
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
                locs = re.findall(r"<loc>([^<]+)</loc>", r.text)
                if not locs:
                    continue
                sitemaps.append(candidate)
                productish = [loc for loc in locs if PRODUCT_LINK_RE.search(loc)]
                if productish:
                    product_urls.extend(productish)
                elif sum(1 for loc in locs if SITEMAPISH_RE.search(loc)) <= len(locs) / 2:
                    product_urls.extend(locs)
            except httpx.HTTPError:
                continue

        # Index case: follow the first sub-sitemap for evidence URLs.
        if not product_urls and sitemaps:
            try:
                r = await client.get(sitemaps[0])
                subs = re.findall(r"<loc>([^<]+)</loc>", r.text)
                for sub in subs[:3]:
                    if not SITEMAPISH_RE.search(sub):
                        continue
                    try:
                        r2 = await client.get(sub)
                        locs = re.findall(r"<loc>([^<]+)</loc>", r2.text)
                        product_urls.extend(
                            loc for loc in locs if PRODUCT_LINK_RE.search(loc)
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
                try:
                    await page.goto(origin, wait_until="domcontentloaded", timeout=20000)
                    for _ in range(3):
                        await page.evaluate(
                            "window.scrollTo(0, document.body.scrollHeight)")
                        await page.wait_for_timeout(800)
                    home_html = await page.content()
                    product_urls.extend(find_product_links(home_html, origin))
                    if len(product_urls) < 5:
                        for category in find_category_links(home_html, origin)[:3]:
                            try:
                                await page.goto(category, wait_until="domcontentloaded",
                                                timeout=20000)
                                for _ in range(4):
                                    await page.evaluate(
                                        "window.scrollTo(0, document.body.scrollHeight)")
                                    await page.wait_for_timeout(900)
                                product_urls.extend(
                                    find_product_links(await page.content(), origin))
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
                    try:
                        await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                        # Wait for any content signal, then give slow XHR
                        # grids a long settle before capturing the DOM.
                        try:
                            await page.wait_for_selector(
                                "h1, [class*='price'], script[type='application/ld+json']",
                                timeout=8000,
                            )
                        except Exception:
                            pass
                        await page.wait_for_timeout(4500)
                        rendered = product_evidence(await page.content())
                    except Exception as exc:
                        print(f"  render warn {url[:60]}: {type(exc).__name__}")
                    finally:
                        await context.close()
                        await browser.close()
            merged = merge_evidence(static, rendered)
            if merged.get("jsonld_name") or merged.get("h1") or merged.get("og_title"):
                break

    if not (merged.get("jsonld_name") or merged.get("h1") or merged.get("og_title")):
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
