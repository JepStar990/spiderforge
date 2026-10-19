"""Config loader tests: strict loading, loud failures, registry reload."""

from __future__ import annotations

import re

import pytest

from spiderforge.config.loader import load_all_sites, load_site_config
from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.errors import ConfigError, ConfigSchemaVersionError

VALID_SITE = """
slug: acme
name: Acme
version: 2
schema_version: 1
base_url: https://acme.example.com
urls:
  - https://acme.example.com/p/1
fields:
  - name: price
    type: price_cents
    required: true
    is_business_key: true
    strategies:
      - kind: jsonld
        selector: "offers.price | [0]"
        transforms:
          - name: price_to_cents
      - kind: css
        selector: ".price"
        transforms:
          - name: strip
          - name: price_to_cents
"""


@pytest.fixture
def site_file(tmp_path):
    path = tmp_path / "acme.yaml"
    path.write_text(VALID_SITE)
    return path


class TestLoadSiteConfig:
    def test_valid_config_loads(self, site_file) -> None:
        cfg = load_site_config(site_file)
        assert cfg.slug == "acme"
        assert cfg.version == 2
        assert cfg.fields[0].strategies[0].transforms[0].name.value == "price_to_cents"

    def test_missing_file(self, tmp_path) -> None:
        with pytest.raises(ConfigError, match="cannot read"):
            load_site_config(tmp_path / "nope.yaml")

    def test_invalid_yaml(self, tmp_path) -> None:
        path = tmp_path / "bad.yaml"
        path.write_text(": : : not yaml")
        with pytest.raises(ConfigError):
            load_site_config(path)

    def test_top_level_not_mapping(self, tmp_path) -> None:
        path = tmp_path / "list.yaml"
        path.write_text("- just\n- a\n- list\n")
        with pytest.raises(ConfigError, match="must be a mapping"):
            load_site_config(path)

    def test_unsupported_schema_version(self, tmp_path) -> None:
        path = tmp_path / "future.yaml"
        path.write_text("slug: x\nschema_version: 99\n")
        with pytest.raises(ConfigSchemaVersionError, match="not supported"):
            load_site_config(path)

    def test_unknown_key_rejected_with_path_context(self, tmp_path) -> None:
        path = tmp_path / "typo.yaml"
        path.write_text(
            "slug: x\nname: X\nbase_url: https://x.example.com\n"
            "urls: [https://x.example.com/a]\n"
            "fieldz: []\n"
        )
        with pytest.raises(ConfigError, match=re.escape("typo.yaml")):
            load_site_config(path)

    def test_no_urls_rejected(self, tmp_path) -> None:
        path = tmp_path / "nourl.yaml"
        path.write_text(
            "slug: x\nname: X\nbase_url: https://x.example.com\n"
            "fields:\n  - {name: t, type: str, strategies: [{kind: css, selector: h1}]}\n"
        )
        with pytest.raises(ConfigError, match="no urls"):
            load_site_config(path)


class TestLoadAllSites:
    def test_loads_all_and_detects_duplicates(self, tmp_path) -> None:
        (tmp_path / "a.yaml").write_text(VALID_SITE)
        (tmp_path / "b.yaml").write_text(VALID_SITE)  # same slug
        with pytest.raises(ConfigError, match="duplicate site slug"):
            load_all_sites(tmp_path)

    def test_one_bad_file_fails_whole_load(self, tmp_path) -> None:
        """A single invalid config must fail loudly, not be skipped."""
        (tmp_path / "good.yaml").write_text(VALID_SITE)
        (tmp_path / "bad.yaml").write_text("slug: bad\nfields: []\n")
        with pytest.raises(ConfigError):
            load_all_sites(tmp_path)

    def test_missing_dir(self, tmp_path) -> None:
        with pytest.raises(ConfigError, match="does not exist"):
            load_all_sites(tmp_path / "missing")


class TestRegistry:
    def test_reload_picks_up_changes(self, tmp_path, caplog) -> None:
        (tmp_path / "a.yaml").write_text(VALID_SITE)
        reg = SiteRegistry(tmp_path)
        assert "acme" in reg.all()

        # version bump + new site
        (tmp_path / "a.yaml").write_text(VALID_SITE.replace("version: 2", "version: 3"))
        (tmp_path / "new.yaml").write_text(VALID_SITE.replace("acme", "newco"))
        reg.reload()
        assert reg.get("acme").version == 3
        assert "newco" in reg.all()
