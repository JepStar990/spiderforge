"""Identity keys: business_key vs stable_key semantics."""

from __future__ import annotations

from spiderforge.contracts.models import SiteConfig
from spiderforge.validation.duplicates import (
    build_records,
    business_key,
    stable_key,
)


def make_config(**overrides: object) -> SiteConfig:
    base: dict[str, object] = {
        "slug": "demo",
        "name": "Demo",
        "base_url": "https://demo.example.com",
        "urls": ["https://demo.example.com/a"],
        "fields": [
            {
                "name": "title",
                "type": "str",
                "strategies": [{"kind": "css", "selector": "h1"}],
            }
        ],
    }
    base.update(overrides)
    return SiteConfig.model_validate(base)


def config_with_keys(business: list[str], stable: list[str]) -> SiteConfig:
    fields: list[dict[str, object]] = [
        {"name": n, "type": "str", "strategies": [{"kind": "css", "selector": "h1"}]}
        for n in dict.fromkeys(business + stable)
    ]
    for field in fields:
        if field["name"] in business:
            field["is_business_key"] = True
        if field["name"] in stable:
            field["is_stable_key"] = True
    return make_config(fields=fields)


class TestStableKey:
    def test_no_stable_fields_gives_none(self) -> None:
        config = make_config()
        assert stable_key({"title": "x"}, config) is None

    def test_single_field(self) -> None:
        config = config_with_keys([], ["sku"])
        assert stable_key({"sku": "PRIME-4650A|16"}, config) == "PRIME-4650A|16"

    def test_multiple_fields_concatenate(self) -> None:
        config = config_with_keys([], ["sku", "size"])
        assert stable_key({"sku": "A", "size": "L"}, config) == "A|L"

    def test_missing_or_empty_part_gives_none(self) -> None:
        config = config_with_keys([], ["sku", "size"])
        assert stable_key({"sku": "A"}, config) is None
        assert stable_key({"sku": "A", "size": ""}, config) is None

    def test_independent_from_business_key(self) -> None:
        config = config_with_keys(["sku"], ["slug"])
        payload = {"sku": "A", "slug": "rug"}
        assert business_key(payload, config) == "A"
        assert stable_key(payload, config) == "rug"

    def test_field_can_be_both(self) -> None:
        config = config_with_keys(["sku"], ["sku"])
        assert business_key({"sku": "A"}, config) == "A"
        assert stable_key({"sku": "A"}, config) == "A"


class TestBuildRecordsIdentity:
    def test_records_carry_both_keys(self) -> None:
        config = config_with_keys(["sku"], ["slug"])
        from spiderforge.contracts.models import ExtractionResult, RawExtraction

        extraction = ExtractionResult(
            items=[RawExtraction(payload={"sku": "A", "slug": "rug", "title": "t"})]
        )
        records = build_records(extraction, config, url="https://demo.example.com/a")
        assert records[0].business_key == "A"
        assert records[0].stable_key == "rug"

    def test_record_without_keys_has_none(self) -> None:
        config = make_config()
        from spiderforge.contracts.models import ExtractionResult, RawExtraction

        extraction = ExtractionResult(items=[RawExtraction(payload={"title": "t"})])
        records = build_records(extraction, config, url="https://demo.example.com/a")
        assert records[0].business_key is None
        assert records[0].stable_key is None

    def test_language_injected_into_payload_and_hash(self) -> None:
        from spiderforge.contracts.models import ExtractionResult, RawExtraction
        from spiderforge.validation.duplicates import canonical_hash

        config = make_config(language="en")
        extraction = ExtractionResult(items=[RawExtraction(payload={"title": "t"})])
        records = build_records(extraction, config, url="https://demo.example.com/a")
        assert records[0].payload["language"] == "en"
        assert records[0].record_hash == canonical_hash({"title": "t", "language": "en"})

    def test_absent_language_leaves_payload_untouched(self) -> None:
        """Configs without language produce no key — existing payloads and
        hashes stay byte-identical, so no re-store happens."""
        from spiderforge.contracts.models import ExtractionResult, RawExtraction

        config = make_config()
        extraction = ExtractionResult(items=[RawExtraction(payload={"title": "t"})])
        records = build_records(extraction, config, url="https://demo.example.com/a")
        assert "language" not in records[0].payload

    def test_extracted_language_field_is_not_overwritten(self) -> None:
        from spiderforge.contracts.models import ExtractionResult, RawExtraction

        config = make_config(language="en")
        extraction = ExtractionResult(
            items=[RawExtraction(payload={"title": "t", "language": "fr"})]
        )
        records = build_records(extraction, config, url="https://demo.example.com/a")
        assert records[0].payload["language"] == "fr"
