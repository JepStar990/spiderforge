"""GDELT config generator: table integrity, config shape, validation."""

from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest
import yaml

SCRIPTS = Path(__file__).resolve().parent.parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

from generate_gdelt_configs import (  # noqa: E402
    LANGUAGES,
    build_config,
    parse_languages_table,
    render_config,
    write_configs,
)

from spiderforge.config import SiteRegistry  # noqa: E402
from spiderforge.config.lint import lint_site_config  # noqa: E402


class TestLanguagesTable:
    def test_all_codes_are_valid_and_unique(self) -> None:
        codes = [code for code, _ in LANGUAGES]
        assert len(codes) == len(set(codes))
        assert all(re.fullmatch(r"[a-z]{3}", code) for code in codes)

    def test_embedded_table_has_the_expected_size(self) -> None:
        assert len(LANGUAGES) == 64
        assert ("axe", "Azerbaijani") in LANGUAGES
        assert ("swa", "Swahili") in LANGUAGES

    def test_parse_languages_table(self) -> None:
        table = "afr\tAfrikaans\nsqi\tAlbanian\nnotalang\tX\n"
        parsed = parse_languages_table(table)
        assert parsed == (("afr", "Afrikaans"), ("sqi", "Albanian"))

    def test_parse_languages_table_rejects_garbage(self) -> None:
        with pytest.raises(ValueError):
            parse_languages_table("no rows here\n")


class TestBuildConfig:
    def test_config_shape(self) -> None:
        cfg = build_config("eng", "English")
        assert cfg["slug"] == "gdelt-eng"
        assert cfg["language"] == "eng"
        assert cfg["gdelt"] == {"sourcelang": "eng", "timespan": "1d", "max_records": 200}
        assert "urls" not in cfg
        assert "feed_extract" not in cfg
        assert cfg["retain_raw_html"] is False
        assert cfg["respect_robots"] is True
        assert cfg["crawl_interval_seconds"] == 86400
        by_name = {f["name"]: f for f in cfg["fields"]}
        assert by_name["title"]["type"] == "str"
        assert by_name["published"]["type"] == "datetime"
        assert by_name["published"]["strategies"][0]["selector"] == "seendate"
        for optional in ("domain", "sourcecountry", "socialimage"):
            assert by_name[optional]["default"] == ""
            assert by_name[optional]["required"] is False

    def test_every_language_constructs_and_lints_clean(self, tmp_path) -> None:
        rendered = {}
        for code, name in LANGUAGES:
            cfg = build_config(code, name)
            rendered[cfg["slug"]] = render_config(cfg)
        assert write_configs(rendered, tmp_path, dry_run=False) == 0
        registry = SiteRegistry(tmp_path)
        assert len(registry.all()) == 64
        for _slug, site in registry.all().items():
            assert lint_site_config(site) == []


class TestRender:
    def test_yaml_roundtrips(self) -> None:
        cfg = build_config("swa", "Swahili")
        text = render_config(cfg)
        body = text.split("slug:", 1)[1]
        loaded = yaml.safe_load("slug:" + body)
        assert loaded["slug"] == cfg["slug"]
        assert "GDELT Project" in text  # citation requirement in header
        assert "www.gdeltproject.org" in text

    def test_dry_run_writes_nothing(self, tmp_path) -> None:
        rendered = {"gdelt-swa": render_config(build_config("swa", "Swahili"))}
        assert write_configs(rendered, tmp_path, dry_run=True) == 0
        assert list(tmp_path.glob("*.yaml")) == []
