"""The extract -> validate -> store content stage.

This is the Phase 3 replacement for the worker's placeholder stage: on
changed content, run the extraction engine, build identity-carrying records,
gate them through the validator, then store valid records or quarantine the
batch. The crawl state is advanced exactly once, in the same transaction as
the records when storing.
"""

from __future__ import annotations

from datetime import UTC, datetime

from spiderforge.contracts.models import (
    CrawlState,
    CrawlStateEnum,
    FetchResult,
    SiteConfig,
    ValidationAction,
)
from spiderforge.extraction.engine import ExtractionEngine
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.pipeline.scheduler import make_seed_due_at
from spiderforge.ports import StorageRepository
from spiderforge.validation.duplicates import build_records
from spiderforge.validation.quarantine import QuarantineGate
from spiderforge.validation.validator import ContractValidator

log = slog.get_logger("pipeline")


class ExtractValidateStoreStage:
    def __init__(
        self,
        storage: StorageRepository,
        engine: ExtractionEngine,
        validator: ContractValidator,
        gate: QuarantineGate,
    ) -> None:
        self._storage = storage
        self._engine = engine
        self._validator = validator
        self._gate = gate

    async def __call__(
        self, result: FetchResult, config: SiteConfig, state: CrawlState
    ) -> CrawlState:
        now = datetime.now(UTC)
        extraction = await self._engine.extract(result.body or b"", config)
        records = build_records(extraction, config, result.url, fetched_at=now)

        state.content_hash = result.content_hash
        state.etag = result.etag
        state.last_modified = result.last_modified
        state.updated_at = now
        state.next_due_at = make_seed_due_at(config.crawl_interval_seconds, now)
        state.state = CrawlStateEnum.ACTIVE
        state.error_count = 0
        state.last_error = None

        if not records:
            # Nothing extracted: still advance the crawl state (the page may
            # legitimately have no items), the selector health already told us.
            await self._storage.upsert_state(state)
            log.warning("no_records_extracted", site=config.slug, url=result.url)
            return state

        report = await self._validator.validate(records, config, result.url)

        if report.action == ValidationAction.STORE:
            # Exact dedupe is enforced by the unique record_hash index;
            # already-known hashes are counted, not re-inserted.
            await self._storage.save_records(records, state)
            metrics.RECORDS_STORED.labels(config.slug).inc(len(records))
            log.info(
                "records_stored",
                site=config.slug,
                count=len(records),
                duplicates=report.is_duplicate,
                url=result.url,
            )
        else:
            await self._gate.handle(records, report, config.slug)
            await self._storage.upsert_state(state)

        return state
