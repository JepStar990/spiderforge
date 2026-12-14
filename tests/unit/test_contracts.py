"""Contract strictness tests: the models must reject anything undeclared."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from spiderforge.contracts.models import (
    BucketConfig,
    CrawlJob,
    CrawlState,
    CrawlStateEnum,
    FieldSpec,
    FieldType,
    ItemsConfig,
    ItemsKind,
    SelectorStrategy,
    SiteConfig,
    StrategyKind,
    ValidationAction,
    ValidationReport,
)


def make_site(**overrides: object) -> SiteConfig:
    base: dict[str, object] = {
        "slug": "demo",
        "name": "Demo",
        "base_url": "https://demo.example.com",
        "urls": ["https://demo.example.com/a"],
        "fields": [
            {
                "name": "title",
                "type": "str",
                "required": True,
                "strategies": [{"kind": "jsonld", "selector": "headline"}],
            }
        ],
    }
    base.update(overrides)
    return SiteConfig.model_validate(base)


class TestSiteConfig:
    def test_minimal_config_roundtrips(self) -> None:
        cfg = make_site()
        assert cfg.slug == "demo"
        assert cfg.version == 1
        assert cfg.fields[0].name == "title"

    def test_unknown_top_level_key_rejected(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            make_site(totally_unknown_key=1)

    def test_unknown_field_key_rejected(self) -> None:
        with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
            make_site(fields=[{"name": "t", "type": "str", "strategies": [], "oops": 1}])

    def test_unknown_strategy_kind_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_site(
                fields=[
                    {
                        "name": "t",
                        "type": "str",
                        "strategies": [{"kind": "jquery", "selector": "#x"}],
                    }
                ]
            )

    def test_bad_slug_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_site(slug="Not_A_Slug!")

    def test_fractional_version_rejected(self) -> None:
        """Config scalars must be the right type: 1.5 is not a version."""
        with pytest.raises(ValidationError):
            make_site(version=1.5)

    def test_runtime_models_are_strict(self) -> None:
        """Runtime models are built in code: coercion there is always a bug."""
        with pytest.raises(ValidationError):
            CrawlJob(site_slug=123, url="https://x")  # type: ignore[arg-type]

    def test_field_requires_at_least_one_strategy(self) -> None:
        with pytest.raises(ValidationError):
            make_site(fields=[{"name": "t", "type": "str", "strategies": []}])

    def test_empty_strategies_field_rejected(self) -> None:
        with pytest.raises(ValidationError):
            make_site(fields=[])

    def test_defaults_applied(self) -> None:
        cfg = make_site()
        assert cfg.rate_limit.bucket.rate > 0
        assert cfg.retry.retryable_statuses == {429, 500, 502, 503}
        assert cfg.validation.max_missing_required_ratio == 0.0
        assert cfg.items.kind == ItemsKind.SINGLE

    def test_effective_domains_defaults_to_base_host(self) -> None:
        assert make_site().effective_domains() == ["demo.example.com"]

    def test_effective_domains_override(self) -> None:
        cfg = make_site(allowed_domains=["cdn.example.com"])
        assert cfg.effective_domains() == ["cdn.example.com"]

    def test_language_pattern(self) -> None:
        assert make_site(language="en").language == "en"
        assert make_site(language="eng").language == "eng"
        assert make_site(language="be-tarask").language == "be-tarask"
        assert make_site(language="simple").language == "simple"
        assert make_site().language is None
        for bad in ("EN", "e", "zh_CN"):
            with pytest.raises(ValidationError):
                make_site(language=bad)

    async def test_crawl_job_document_meta_round_trips_json(self) -> None:
        """document_meta must survive the arq boundary untouched: the task
        decodes the JSON job dict (stringified datetimes coerced) and the
        strict contract must still accept it."""
        from spiderforge.queue.arq_backend import make_crawl_function

        job = CrawlJob(
            site_slug="demo",
            url="https://demo.example.com/a",
            document_meta={"title": "x", "published": "Wed, 10 Dec 2026 10:00:00 +0200"},
        )
        revived: list[CrawlJob] = []

        async def process(decoded: CrawlJob) -> None:
            revived.append(decoded)

        await make_crawl_function(process)({}, job.model_dump(mode="json"))
        assert revived[0].document_meta == job.document_meta
        assert CrawlJob(site_slug="demo", url="https://demo.example.com/a").document_meta is None

    def test_crawl_job_document_meta_requires_strings(self) -> None:
        """_STRICT: a non-str value in document_meta is a construction bug."""
        with pytest.raises(ValidationError):
            CrawlJob(
                site_slug="demo",
                url="https://demo.example.com/a",
                document_meta={"title": 1},  # type: ignore[dict-item]
            )

    def test_gdelt_config_bounds(self) -> None:
        from spiderforge.contracts.models import GdeltConfig

        assert GdeltConfig.model_validate(
            {"sourcelang": "eng"}
        ).sourcelang == "eng"
        assert GdeltConfig.model_validate(
            {"sourcelang": "eng", "max_records": 250}
        ).max_records == 250
        for bad in ({"sourcelang": "ENG"}, {"sourcelang": "english"}):
            with pytest.raises(ValidationError):
                GdeltConfig.model_validate(bad)
        for bad_records in (0, 251):
            with pytest.raises(ValidationError):
                GdeltConfig.model_validate({"sourcelang": "eng", "max_records": bad_records})

    def test_site_config_accepts_gdelt_block(self) -> None:
        cfg = make_site(gdelt={"sourcelang": "eng"})
        assert cfg.gdelt is not None
        assert cfg.gdelt.timespan == "1d"


class TestFieldSpec:
    def test_business_key_field(self) -> None:
        spec = FieldSpec.model_validate(
            {
                "name": "id",
                "type": "int",
                "is_business_key": True,
                "strategies": [{"kind": "attribute", "selector": "data-id"}],
            }
        )
        assert spec.is_business_key
        assert spec.type == FieldType.INT

    def test_stable_key_field(self) -> None:
        spec = FieldSpec.model_validate(
            {
                "name": "slug",
                "type": "str",
                "is_stable_key": True,
                "strategies": [{"kind": "css", "selector": "meta[property='og:url']"}],
            }
        )
        assert spec.is_stable_key
        assert not spec.is_business_key

    def test_default_value_allowed_for_non_required(self) -> None:
        spec = FieldSpec.model_validate(
            {
                "name": "rating",
                "type": "float",
                "required": False,
                "default": 0.0,
                "strategies": [{"kind": "css", "selector": ".rating"}],
            }
        )
        assert spec.default == 0.0


class TestRateLimitConfig:
    def test_zero_rate_rejected(self) -> None:
        with pytest.raises(ValidationError):
            BucketConfig.model_validate({"rate": 0.0})

    def test_negative_burst_rejected(self) -> None:
        with pytest.raises(ValidationError):
            BucketConfig.model_validate({"rate": 1.0, "burst": -1})

    def test_aimd_capacity_bounds(self) -> None:
        from spiderforge.contracts.models import AimdConfig

        with pytest.raises(ValidationError):
            AimdConfig.model_validate({"initial_concurrency": 0})
        with pytest.raises(ValidationError):
            AimdConfig.model_validate({"max_concurrency": 0})


class TestRuntimeModels:
    def test_crawl_job_json_serializable(self) -> None:
        job = CrawlJob(site_slug="demo", url="https://demo.example.com/a")
        assert '"site_slug"' in job.model_dump_json()

    def test_crawl_state_defaults_active(self) -> None:
        state = CrawlState(url="https://x", site_slug="demo")
        assert state.state == CrawlStateEnum.ACTIVE
        assert state.error_count == 0

    def test_validation_report_defaults(self) -> None:
        report = ValidationReport(ok=True, action=ValidationAction.STORE)
        assert report.issues == []
        assert not report.drift_detected

    def test_fetch_result_allows_none_status_for_network_errors(self) -> None:
        from spiderforge.contracts.models import FetchResult

        result = FetchResult(url="https://x", error="connection refused")
        assert result.status_code is None
        assert result.error == "connection refused"


class TestStrategyKinds:
    def test_all_kinds_parse(self) -> None:
        for kind in StrategyKind:
            s = SelectorStrategy.model_validate({"kind": kind.value, "selector": "#x"})
            assert s.kind == kind

    def test_items_kinds(self) -> None:
        for kind in ItemsKind:
            items = ItemsConfig.model_validate({"kind": kind.value})
            assert items.kind == kind
