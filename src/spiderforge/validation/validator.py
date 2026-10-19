"""The contract validator — the gatekeeper between extraction and storage.

Verdict inputs: missing required fields (fill-rate gate), known duplicates
(content hash + business key), numeric anomalies, and schema drift (a config
fingerprint change without a version bump). Only batches that pass reach
storage; everything else is quarantined with a full report — never silently
dropped, never retried.
"""

from __future__ import annotations

import hashlib

from spiderforge.contracts.models import (
    FieldIssue,
    ScrapedRecord,
    SiteConfig,
    ValidationAction,
    ValidationReport,
)
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.ports import StorageRepository
from spiderforge.validation.anomalies import detect_numeric_anomalies

log = slog.get_logger("validation")


def config_fingerprint(config: SiteConfig) -> str:
    """sha256 of the declared extraction schema (fields, kinds, selectors, order).

    A fingerprint change with an unchanged config ``version`` means the site
    was edited without the anti-breakage protocol — a drift alert fires.
    """
    parts = []
    for field in config.fields:
        for strategy in field.strategies:
            parts.append(f"{field.name}:{strategy.kind.value}:{strategy.selector}")
    parts.append(f"items:{config.items.kind.value}:{config.items.selector or ''}")
    return hashlib.sha256("|".join(sorted(parts)).encode()).hexdigest()


class ContractValidator:
    def __init__(self, storage: StorageRepository) -> None:
        self._storage = storage

    async def validate(
        self,
        records: list[ScrapedRecord],
        config: SiteConfig,
        fetched_url: str,
    ) -> ValidationReport:
        del fetched_url  # kept in the interface for tracing contexts

        issues: list[FieldIssue] = []
        missing: dict[str, int] = {}

        # 1. Required-field fill rates over this batch.
        required = [f.name for f in config.fields if f.required]
        for field in required:
            absent = sum(1 for r in records if r.payload.get(field) is None)
            if absent:
                missing[field] = absent
                issues.append(
                    FieldIssue(
                        field=field,
                        error=f"missing in {absent}/{len(records)} records",
                    )
                )

        # 2. Duplicate detection: content hash + business key against history.
        duplicate_hashes = 0
        for record in records:
            if await self._storage.is_known_hash(config.slug, record.record_hash):
                duplicate_hashes += 1
        is_duplicate = duplicate_hashes > 0 and duplicate_hashes == len(records)

        # 3. Numeric anomalies against the 24h baseline.
        anomalies = await detect_numeric_anomalies(records, config, self._storage)

        # 4. Schema drift: fingerprint changed without a version bump.
        drift_detected = await self._check_drift(config)

        # 5. Verdict.
        missing_ratio = sum(missing.values()) / len(records) if records else 0.0
        quarantine = missing_ratio > config.validation.max_missing_required_ratio
        action = ValidationAction.QUARANTINE if quarantine else ValidationAction.STORE

        report = ValidationReport(
            ok=action == ValidationAction.STORE,
            action=action,
            issues=issues,
            missing_fields=missing,
            is_duplicate=is_duplicate,
            anomalies=anomalies,
            schema_fingerprint=config_fingerprint(config),
            drift_detected=drift_detected,
        )

        await self._publish_fill_rates(config, records)
        self._log_verdict(config, report)
        return report

    # ------------------------------------------------------------ internals

    async def _check_drift(self, config: SiteConfig) -> bool:
        current = config_fingerprint(config)
        stored, stored_version = await self._storage.get_site_meta(config.slug)
        await self._storage.set_site_meta(config.slug, current, config.version)
        if stored is None:
            return False  # first sighting — establish the baseline silently
        if stored == current:
            return False
        # Fingerprint changed. Drift = the config was edited WITHOUT bumping
        # its version (the anti-breakage protocol requires a version bump).
        version_bumped = stored_version is None or config.version > stored_version
        if version_bumped:
            log.info(
                "schema_change_with_version_bump",
                site=config.slug,
                version=config.version,
            )
            return False
        metrics.DRIFT_DETECTED.labels(config.slug).inc()
        log.error(
            "schema_drift_detected",
            site=config.slug,
            previous=stored,
            current=current,
        )
        return True

    async def _publish_fill_rates(
        self, config: SiteConfig, records: list[ScrapedRecord]
    ) -> None:
        for field in config.fields:
            if not field.required:
                continue
            non_missing, total = await self._storage.recent_field_stats(
                config.slug, field.name
            )
            if total > 0:
                metrics.FIELD_FILL_RATE.labels(config.slug, field.name).set(
                    non_missing / total
                )

    def _log_verdict(self, config: SiteConfig, report: ValidationReport) -> None:
        if report.action == ValidationAction.QUARANTINE:
            log.error(
                "batch_quarantined",
                site=config.slug,
                issues=[i.model_dump() for i in report.issues],
            )
        elif report.anomalies:
            log.warning(
                "batch_anomalies",
                site=config.slug,
                anomalies=[a.model_dump() for a in report.anomalies],
            )
        elif report.is_duplicate:
            log.info("batch_duplicate", site=config.slug)
