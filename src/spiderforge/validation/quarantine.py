"""The quarantine gate — bad data never reaches storage.

Quarantined records are persisted with their full validation report for
auditing (never silently dropped) and counted for alert rules.
"""

from __future__ import annotations

from spiderforge.contracts.models import ScrapedRecord, ValidationReport
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.ports import StorageRepository

log = slog.get_logger("quarantine")


class QuarantineGate:
    def __init__(self, storage: StorageRepository) -> None:
        self._storage = storage

    async def handle(
        self,
        records: list[ScrapedRecord],
        report: ValidationReport,
        site_slug: str,
    ) -> None:
        await self._storage.quarantine(records, report)
        metrics.QUARANTINED.labels(site_slug).inc(len(records))
        log.error(
            "quarantined_records",
            site=site_slug,
            count=len(records),
            fingerprint=report.schema_fingerprint,
        )
