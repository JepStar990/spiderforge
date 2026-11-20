"""Regenerate the urls: block of the onedayonly site config from today's homepage.

onedayonly.co.za keeps product pages out of its sitemap and deal slugs
carry the date, so a static URL list goes stale within a day. This script
refreshes it: fetch the homepage, extract the current /products/ links,
and rewrite the urls: block in the site config. Run it on cron right
before the worker:

  uv run python scripts/refresh_onedayonly.py

Exit codes: 0 = updated or nothing to do, 1 = failure (bad config, fetch
error, or suspiciously few links found). A failure leaves the existing
config untouched.
"""

from __future__ import annotations

import argparse
import re
import sys
import tempfile
from pathlib import Path

import httpx
from parsel import Selector

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from spiderforge.config import SiteRegistry  # noqa: E402

DEFAULT_CONFIG = "configs/sites/onedayonly.yaml"
DEFAULT_HOMEPAGE = "https://www.onedayonly.co.za/"
LINK_PATTERN = re.compile(r"^/products/[a-z0-9][a-z0-9-]*$")
# A healthy homepage lists hundreds of deals. If we see fewer than this,
# the page layout likely changed — fail loudly instead of wiping the list.
MIN_LINKS = 10


def extract_product_links(html: str, base_url: str) -> list[str]:
    """Pull unique absolute product URLs out of the homepage markup."""
    selector = Selector(text=html)
    hrefs = selector.css("a::attr(href)").getall()
    origin = base_url.rstrip("/")
    paths: set[str] = set()
    for href in hrefs:
        path = href.split("?", 1)[0]
        if path.startswith(origin):
            path = path[len(origin):]
        if LINK_PATTERN.match(path):
            paths.add(path)
    return sorted(f"{origin}{path}" for path in paths)


def rewrite_urls_block(config_text: str, urls: list[str]) -> str:
    """Replace the top-level urls: block, preserving the rest of the file."""
    lines = config_text.splitlines()
    start = None
    end = None
    for i, line in enumerate(lines):
        if line.startswith("urls:"):
            start = i
            continue
        if start is not None and line and not line[0].isspace() and ":" in line.split("#", 1)[0]:
            end = i
            break
    if start is None or end is None:
        raise ValueError("config has no top-level urls: block to rewrite")

    block = ["urls:"] + [f"  - {url}" for url in urls]
    return "\n".join(lines[:start] + block + lines[end:]) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--config", default=DEFAULT_CONFIG, help="site config YAML to refresh")
    parser.add_argument("--homepage", default=DEFAULT_HOMEPAGE, help="page listing today's deals")
    parser.add_argument("--dry-run", action="store_true", help="report only, do not write")
    args = parser.parse_args()

    config_path = Path(args.config)
    if not config_path.is_file():
        print(f"error: config not found: {config_path}", file=sys.stderr)
        return 1

    try:
        registry = SiteRegistry(config_path.parent)
    except Exception as exc:
        print(f"error: current config does not validate: {exc}", file=sys.stderr)
        return 1

    try:
        site_config = registry.get(config_path.stem)
    except Exception as exc:
        print(f"error: cannot load {config_path.stem}: {exc}", file=sys.stderr)
        return 1

    headers = {}
    if site_config.user_agent:
        headers["User-Agent"] = site_config.user_agent
    try:
        response = httpx.get(args.homepage, headers=headers, timeout=30.0, follow_redirects=True)
        response.raise_for_status()
    except httpx.HTTPError as exc:
        print(f"error: homepage fetch failed: {exc}", file=sys.stderr)
        return 1

    urls = extract_product_links(response.text, site_config.base_url)
    if len(urls) < MIN_LINKS:
        print(
            f"error: only {len(urls)} product links found (expected >= {MIN_LINKS}); "
            "homepage may have changed — refusing to rewrite",
            file=sys.stderr,
        )
        return 1

    old_urls = set(site_config.urls)
    new_urls = set(urls)
    added = sorted(new_urls - old_urls)
    removed = sorted(old_urls - new_urls)

    new_text = rewrite_urls_block(config_path.read_text(), urls)

    # Validate the new config before touching the real file: a config that
    # fails strict validation must never be written to disk.
    with tempfile.TemporaryDirectory() as td:
        (Path(td) / config_path.name).write_text(new_text)
        try:
            SiteRegistry(Path(td))
        except Exception as exc:
            print(f"error: refreshed config does not validate: {exc}", file=sys.stderr)
            return 1

    print(
        f"{config_path.stem}: {len(urls)} urls "
        f"({len(added)} added, {len(removed)} removed)"
    )
    if not (added or removed):
        print("no change — config already current")
        return 0
    if args.dry_run:
        print("dry run — no changes written")
        return 0
    config_path.write_text(new_text)
    print(f"wrote {config_path}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
