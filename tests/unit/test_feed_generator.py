"""Curated feed config generator: table integrity, shape, validation."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import yaml

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from generate_feed_configs import (  # noqa: E402
    SOURCES,
    build_config,
    render_config,
    write_configs,
)

from spiderforge.config import SiteRegistry  # noqa: E402
from spiderforge.config.lint import lint_site_config  # noqa: E402


def all_rows():
    return [
        (source, code, name)
        for source in SOURCES
        for code, name in source.languages
    ]


class TestTableIntegrity:
    def test_slugs_unique_and_registry_safe(self) -> None:
        slugs = [build_config(s, c, n)["slug"] for s, c, n in all_rows()]
        assert len(slugs) == len(set(slugs))
        assert all(re.fullmatch(r"^[a-z0-9][a-z0-9-]*$", slug) for slug in slugs)

    def test_codes_are_lowercase_two_letters(self) -> None:
        for source, code, _ in all_rows():
            assert re.fullmatch(r"^[a-z]{2}$", code), source.prefix

    def test_family_sizes(self) -> None:
        by_prefix: dict[str, int] = {}
        for source, _, _ in all_rows():
            by_prefix[source.prefix] = by_prefix.get(source.prefix, 0) + 1
        assert by_prefix == {"bbc": 13, "voa": 7, "dw": 4, "trt": 4, "f24": 4}


class TestBuildConfig:
    def test_bbc_shape(self) -> None:
        cfg = build_config(next(s for s in SOURCES if s.prefix == "bbc"), "sw", "Swahili")
        assert cfg["slug"] == "bbc-sw"
        assert cfg["feed_urls"] == ["https://feeds.bbci.co.uk/swahili/rss.xml"]
        assert cfg["language"] == "sw"
        assert cfg["feed_extract"] is True
        assert cfg["allowed_domains"] == ["bbc.com", "bbc.co.uk"]
        by_name = {f["name"]: f for f in cfg["fields"]}
        assert by_name["published"]["required"] is False  # BBC pubDate quirk
        assert by_name["title"]["required"] is True

    def test_voa_shape_uses_per_language_host(self) -> None:
        cfg = build_config(next(s for s in SOURCES if s.prefix == "voa"), "nd", "Ndebele")
        assert cfg["feed_urls"] == ["https://www.voandebele.com/api/"]
        assert cfg["base_url"] == "https://www.voandebele.com"
        assert cfg["language"] == "nd"

    def test_non_bbc_published_required(self) -> None:
        cfg = build_config(next(s for s in SOURCES if s.prefix == "dw"), "ar", "Arabic")
        by_name = {f["name"]: f for f in cfg["fields"]}
        assert by_name["published"]["required"] is True
        assert "allowed_domains" not in cfg

    def test_every_config_renders_loads_and_lints_clean(self, tmp_path) -> None:
        rendered = {}
        for source, code, name in all_rows():
            cfg = build_config(source, code, name)
            rendered[cfg["slug"]] = render_config(cfg)
        assert write_configs(rendered, tmp_path, dry_run=False) == 0
        registry = SiteRegistry(tmp_path)
        assert len(registry.all()) == 32
        for _slug, site in registry.all().items():
            assert lint_site_config(site) == []


class TestRender:
    def test_yaml_roundtrips(self) -> None:
        cfg = build_config(next(s for s in SOURCES if s.prefix == "bbc"), "ha", "Hausa")
        text = render_config(cfg)
        body = text.split("slug:", 1)[1]
        loaded = yaml.safe_load("slug:" + body)
        assert loaded["slug"] == cfg["slug"]
        assert "BBC quirk" in text

    def test_dry_run_writes_nothing(self, tmp_path) -> None:
        cfg = build_config(next(s for s in SOURCES if s.prefix == "f24"), "es", "Spanish")
        rendered = {cfg["slug"]: render_config(cfg)}
        assert write_configs(rendered, tmp_path, dry_run=True) == 0
        assert list(tmp_path.glob("*.yaml")) == []
