"""Contract validator: quarantine gate, dupes, anomalies, drift."""

from __future__ import annotations

from datetime import UTC, datetime

from spiderforge.contracts.models import ScrapedRecord, SiteConfig, ValidationAction
from spiderforge.validation import ContractValidator
from spiderforge.validation.duplicates import build_records


class FakeStorage:
    """In-memory storage double — the validator only touches these methods."""

    def __init__(self, **overrides: object) -> None:
        self._known_hashes: set[str] = set(overrides.pop("known_hashes", set()))
        self.numeric_stats: tuple[float, float, int] | None = overrides.pop(
            "numeric_stats", None
        )
        self.fingerprint: str | None = overrides.pop("fingerprint", None)
        self.version: int | None = overrides.pop("version", None)
        self.overrides = overrides

    async def known_hashes(self, site_slug: str, record_hashes: list[str]) -> set[str]:
        del site_slug
        return self._known_hashes & set(record_hashes)

    async def recent_numeric_stats(
        self, site_slug: str, field: str
    ) -> tuple[float, float, int] | None:
        del site_slug, field
        return self.numeric_stats

    async def get_site_meta(self, site_slug: str) -> tuple[str | None, int | None]:
        del site_slug
        return (self.fingerprint, self.version)

    async def set_site_meta(self, site_slug: str, fingerprint: str, version: int) -> None:
        del site_slug
        self.fingerprint = fingerprint
        self.version = version

    async def recent_field_stats(self, site_slug: str, field: str) -> tuple[int, int]:
        del site_slug, field
        return self.overrides.get("fill_stats", (10, 10))  # type: ignore[return-value]


def record(site: str, **payload: object) -> ScrapedRecord:
    from spiderforge.validation.duplicates import canonical_hash

    return ScrapedRecord(
        site_slug=site,
        url="https://x.example.com/a",
        fetched_at=datetime.now(UTC),
        payload={k: v for k, v in payload.items()},
        record_hash=canonical_hash({k: v for k, v in payload.items()}),
    )


def cfg(**overrides: object) -> SiteConfig:
    base: dict[str, object] = {
        "slug": "shop",
        "name": "Shop",
        "base_url": "https://x.example.com",
        "urls": ["https://x.example.com/a"],
        "fields": [
            {
                "name": "name",
                "type": "str",
                "required": True,
                "strategies": [{"kind": "css", "selector": ".name"}],
            },
            {
                "name": "price",
                "type": "price_cents",
                "required": True,
                "strategies": [{"kind": "css", "selector": ".price"}],
            },
        ],
    }
    base.update(overrides)
    return SiteConfig.model_validate(base)


class TestValidator:
    async def test_complete_batch_stores(self) -> None:
        storage = FakeStorage()
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        records = [record("shop", name="Widget", price=1299)]
        report = await validator.validate(records, cfg(), "https://x.example.com/a")
        assert report.ok
        assert report.action == ValidationAction.STORE
        assert report.missing_fields == {}

    async def test_missing_required_field_quarantines(self) -> None:
        storage = FakeStorage()
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        records = [record("shop", name="Widget")]  # price missing
        report = await validator.validate(records, cfg(), "https://x")
        assert not report.ok
        assert report.action == ValidationAction.QUARANTINE
        assert report.missing_fields == {"price": 1}

    async def test_batch_atomic_sites_report_no_split(self) -> None:
        """Without partial_batches the report carries no per-record split —
        the stage keeps the all-or-nothing flow."""
        storage = FakeStorage()
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        records = [record("shop", name="Widget"), record("shop", name="W", price=1)]
        report = await validator.validate(records, cfg(), "https://x")
        assert report.action == ValidationAction.QUARANTINE
        assert report.store_count == 0
        assert report.quarantine_count == 0

    async def test_partial_batches_report_the_split(self) -> None:
        """partial_batches sites get per-record counts next to the batch
        verdict — 6 incomplete records out of 771 no longer condemn all."""
        storage = FakeStorage()
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        config = cfg(validation={"partial_batches": True})
        records = [record("shop", name="Widget", price=1299) for _ in range(765)]
        records += [record("shop", name="Widget") for _ in range(6)]  # no price
        report = await validator.validate(records, config, "https://x")
        assert report.action == ValidationAction.QUARANTINE
        assert report.store_count == 765
        assert report.quarantine_count == 6

    async def test_partition_records_splits_by_required_fields(self) -> None:
        from spiderforge.validation.validator import partition_records

        config = cfg()
        records = [
            record("shop", name="Widget", price=1299),
            record("shop", name="Widget"),  # price missing
            record("shop", name="Gadget", price=500),  # complete
        ]
        valid, invalid = partition_records(records, config)
        assert [r.payload["name"] for r in valid] == ["Widget", "Gadget"]
        assert [r.payload["name"] for r in invalid] == ["Widget"]

    async def test_known_hash_flags_duplicate(self) -> None:
        records = [record("shop", name="Widget", price=1299)]
        storage = FakeStorage(known_hashes={records[0].record_hash})
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        report = await validator.validate(records, cfg(), "https://x")
        assert report.is_duplicate

    async def test_numeric_anomaly_detected(self) -> None:
        # Baseline: price mean 1300, std 10 -> 5000 is 370 sigma out.
        storage = FakeStorage(numeric_stats=(1300.0, 10.0, 100))
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        records = [record("shop", name="Widget", price=5000)]
        report = await validator.validate(records, cfg(), "https://x")
        assert len(report.anomalies) == 1
        assert report.anomalies[0].field == "price"

    async def test_anomaly_does_not_quarantine(self) -> None:
        storage = FakeStorage(numeric_stats=(1300.0, 10.0, 100))
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        records = [record("shop", name="Widget", price=5000)]
        report = await validator.validate(records, cfg(), "https://x")
        assert report.action == ValidationAction.STORE  # flagged, but valid

    async def test_fingerprint_baseline_no_drift(self) -> None:
        storage = FakeStorage(fingerprint=None)
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        report = await validator.validate([record("shop", name="W", price=1)], cfg(), "https://x")
        assert not report.drift_detected
        assert storage.fingerprint is not None

    async def test_fingerprint_change_without_version_bump_is_drift(self) -> None:
        # Same version (1), different fingerprint: selectors were edited
        # without the required version bump -> drift.
        storage = FakeStorage(fingerprint="completely-different", version=1)
        validator = ContractValidator(storage)  # type: ignore[arg-type]
        report = await validator.validate([record("shop", name="W", price=1)], cfg(), "https://x")
        assert report.drift_detected

    async def test_version_bump_changes_fingerprint_without_drift(self) -> None:
        v1 = cfg()
        first = ContractValidator(FakeStorage())  # type: ignore[arg-type]
        await first.validate([record("shop", name="W", price=1)], v1, "https://x")
        # Same selectors, bumped version -> new fingerprint, no drift.
        v2 = cfg(version=2)
        validator = ContractValidator(first._storage)  # type: ignore[arg-type,attr-defined]
        report = await validator.validate([record("shop", name="W", price=1)], v2, "https://x")
        assert not report.drift_detected

    async def test_build_records_keeps_empty_items_for_validation(self) -> None:
        """An all-failed item must reach the validator, not vanish silently."""
        from spiderforge.contracts.models import ExtractionResult, RawExtraction

        extraction = ExtractionResult(
            items=[RawExtraction(payload={}), RawExtraction(payload={"name": "W", "price": 1})]
        )
        records = build_records(extraction, cfg(), "https://x")
        assert len(records) == 2
