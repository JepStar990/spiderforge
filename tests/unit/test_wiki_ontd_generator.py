"""Wikimedia on-this-day config generator: pure functions, YAML roundtrip,
census verdicts, and the widened language pattern. Zero network."""

from __future__ import annotations

import asyncio
import itertools
import json
import sys
from pathlib import Path

import httpx
import pytest
import yaml
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))

from generate_wiki_ontd import (
    CensusVerdict,
    LanguageInfo,
    build_config,
    build_date_urls,
    census,
    classify_feed,
    parse_sitematrix,
    render_config,
)

from spiderforge.config import SiteRegistry
from spiderforge.config.lint import lint_site_config
from spiderforge.contracts.models import SiteConfig

BASE_URL = "https://en.wikipedia.org"

SITEMATRIX_FIXTURE = {
    "sitematrix": {
        "count": 3,
        "0": {"code": "aa", "name": "Qafár af", "site": [{"code": "wiki", "closed": True}]},
        "1": {
            "code": "en",
            "name": "English",
            "localname": "English",
            "dir": "ltr",
            "site": [
                {"code": "wiki", "dbname": "enwiki", "closed": False},
                {"code": "wiktionary", "dbname": "enwiktionary"},
            ],
        },
        "2": {
            "code": "lzh",
            "name": "Literary Chinese",
            "localname": "文言",
            "dir": "ltr",
            "site": [{"code": "wiki", "closed": False}],
        },
        "3": {"code": "zh-classical", "name": "Legacy alias", "site": []},
        "4": {"code": "fy", "name": "Frysk", "site": [{"code": "wiktionary"}]},
    },
    "specials": [{"code": "abstract", "url": "https://abstract.wikipedia.org"}],
}

EMPTY_FEED = b'{"selected":{},"births":{},"deaths":{},"events":{},"holidays":{}}'


class TestBuildDateUrls:
    def test_366_zero_padded_increasing_urls_with_feb29(self) -> None:
        urls = build_date_urls(BASE_URL)
        assert len(urls) == 366
        assert len(set(urls)) == 366
        assert urls[0].endswith("/all/01/01")
        assert urls[-1].endswith("/all/12/31")
        assert all(
            f"{BASE_URL}/api/rest_v1/feed/onthisday/all/" in url for url in urls
        )
        dates = [url.rsplit("/", 2)[-2:] for url in urls]
        assert all(len(mm) == 2 and len(dd) == 2 for mm, dd in dates)
        assert any(mm == "02" and dd == "29" for mm, dd in dates)
        for (mm1, dd1), (mm2, dd2) in itertools.pairwise(dates):
            assert (mm1, dd1) < (mm2, dd2)


class TestParseSitematrix:
    def test_open_wikis_survive_everything_else(self) -> None:
        languages = parse_sitematrix(SITEMATRIX_FIXTURE)
        assert [info.code for info in languages] == ["en", "lzh"]
        assert languages[0].name == "English"
        # Closed wiki (aa), legacy alias with no sites (zh-classical),
        # non-wiki-only group (fy), and specials are all dropped.


class TestClassifyFeed:
    def test_populated_lists(self) -> None:
        body = json.dumps(
            {"selected": [], "births": [], "deaths": [], "events": [], "holidays": []}
        ).encode()
        assert classify_feed(200, "application/json", body) is CensusVerdict.POPULATED

    def test_all_empty_objects_are_empty(self) -> None:
        assert classify_feed(200, "application/json", EMPTY_FEED) is CensusVerdict.EMPTY

    def test_missing_feed_is_unavailable(self) -> None:
        assert classify_feed(404, "text/html", b"") is CensusVerdict.UNAVAILABLE

    def test_throttle_responses(self) -> None:
        assert classify_feed(429, "text/plain", b"") is CensusVerdict.THROTTLED
        assert classify_feed(500, "text/plain", b"") is CensusVerdict.THROTTLED
        # Wikimedia's per-IP throttle page is 200 + plain text.
        assert (
            classify_feed(200, "text/plain", b"You are making too many requests")
            is CensusVerdict.THROTTLED
        )


class TestBuildConfig:
    def test_config_shape(self) -> None:
        cfg = build_config(LanguageInfo("en", "English", "English", "ltr"))
        assert cfg["slug"] == "wiki-ontd-en"
        assert cfg["name"] == "Wikipedia On this day (English)"
        assert cfg["language"] == "en"
        assert cfg["version"] == 1 and cfg["schema_version"] == 1
        assert len(cfg["urls"]) == 366
        assert cfg["items"] == {"kind": "json", "selector": "values(@)[]"}
        assert cfg["retain_raw_html"] is False
        assert cfg["respect_robots"] is False
        assert cfg["crawl_interval_seconds"] == 86400
        assert cfg["rate_limit"]["bucket"]["rate"] == 1.0
        assert cfg["rate_limit"]["aimd"]["max_concurrency"] == 2
        assert cfg["retry"]["max_retries"] == 3
        # Year-less feed entries must quarantine individually, not sink
        # the whole day-batch (issue #64).
        assert cfg["validation"]["partial_batches"] is True
        assert cfg["validation"]["max_missing_required_ratio"] == 0.0
        ua = cfg["user_agent"]
        assert ua.startswith("SpiderforgeBot/0.1 (")
        assert "python-httpx/" in ua

    def test_config_constructs_for_qualified_codes(self) -> None:
        """The widened language pattern must accept every sitematrix code
        shape (be-tarask, zh-min-nan, simple)."""
        for code in ("be-tarask", "zh-min-nan", "simple"):
            cfg = build_config(LanguageInfo(code, code, code, "ltr"))
            site = SiteConfig(**cfg)
            assert site.slug == f"wiki-ontd-{code}"
            assert site.language == code


class TestRenderRoundtrip:
    def test_yaml_loads_back_to_the_same_dict(self) -> None:
        cfg = build_config(LanguageInfo("en", "English", "English", "ltr"))
        loaded = yaml.safe_load(render_config(cfg))
        assert loaded == cfg

    def test_rendered_file_strict_loads_and_lints_clean(self, tmp_path) -> None:
        cfg = build_config(LanguageInfo("en", "English", "English", "ltr"))
        (tmp_path / "wiki-ontd-en.yaml").write_text(render_config(cfg))
        registry = SiteRegistry(tmp_path)
        site = registry.get("wiki-ontd-en")
        assert site.language == "en"
        assert lint_site_config(site) == []


class TestCensusWithFakeTransport:
    async def test_verdicts_and_throttle_recovery_pass(self) -> None:
        hits: dict[str, int] = {}

        def handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            hits[host] = hits.get(host, 0) + 1
            if host == "en.wikipedia.org":
                body = json.dumps(
                    {"events": [{"year": 1901, "text": "x"}]}
                )
                return httpx.Response(200, json=json.loads(body))
            if host == "pl.wikipedia.org":
                return httpx.Response(200, content=EMPTY_FEED)
            if host == "fr.wikipedia.org":
                # First hit: per-IP throttle page; recovery pass succeeds.
                if hits[host] == 1:
                    return httpx.Response(200, text="You are making too many requests")
                body = json.dumps({"events": [{"year": 1789, "text": "y"}]})
                return httpx.Response(200, json=json.loads(body))
            return httpx.Response(404)

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            verdicts = await census(
                client,
                ["en", "pl", "fr"],
                "01/01",
                "https://{lang}.wikipedia.org",
                delay_s=0.0,
                backoff_s=0.0,
                sleep=lambda _: asyncio.sleep(0),
            )

        assert verdicts == {
            "en": CensusVerdict.POPULATED,
            "pl": CensusVerdict.EMPTY,
            "fr": CensusVerdict.POPULATED,
        }
        assert hits["fr.wikipedia.org"] == 2  # throttle -> recovery re-probe
        assert hits["en.wikipedia.org"] == 1


class TestLanguagePattern:
    def make_site(self, language: str) -> SiteConfig:
        return SiteConfig.model_validate(
            {
                "slug": "demo",
                "name": "Demo",
                "base_url": "https://demo.example.com",
                "urls": ["https://demo.example.com/a"],
                "language": language,
                "fields": [
                    {"name": "t", "type": "str", "strategies": [{"kind": "css", "selector": "h1"}]}
                ],
            }
        )

    def test_qualified_and_long_codes_accepted(self) -> None:
        for code in ("en", "eng", "be-tarask", "zh-min-nan", "simple", "tokipona"):
            assert self.make_site(code).language == code

    def test_bad_codes_rejected(self) -> None:
        for bad in ("EN", "e", "zh_CN", "en--gb"):
            with pytest.raises(ValidationError):
                self.make_site(bad)
