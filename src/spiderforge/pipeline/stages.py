"""The extract -> validate -> store content stage.

This is the Phase 3 replacement for the worker's placeholder stage: on
changed content, run the extraction engine, build identity-carrying records,
gate them through the validator, then store valid records or quarantine the
batch. The crawl state is advanced exactly once, in the same transaction as
the records when storing.
"""

from __future__ import annotations

import hashlib
from datetime import UTC, datetime

from spiderforge.contracts.models import (
    CrawlState,
    CrawlStateEnum,
    FetchResult,
    SiteConfig,
    ValidationAction,
)
from spiderforge.extraction.engine import ExtractionEngine
from spiderforge.extraction.shadow import ShadowRunner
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
        shadow: ShadowRunner | None = None,
    ) -> None:
        self._storage = storage
        self._engine = engine
        self._validator = validator
        self._gate = gate
        self._shadow = shadow

    async def __call__(
        self, result: FetchResult, config: SiteConfig, state: CrawlState
    ) -> CrawlState:
        now = datetime.now(UTC)

        # Raw retention: keep the fetched body before anything can drop it.
        # Persisted first so every outcome below (store, quarantine,
        # no-records) has its raw page available for re-extraction.
        if config.retain_raw_html and result.body:
            content_hash = result.content_hash or hashlib.sha256(result.body).hexdigest()
            stored = await self._storage.save_raw_page(
                site_slug=config.slug,
                url=result.url,
                fetched_at=result.fetched_at,
                content_hash=content_hash,
                content_type=result.headers.get("content-type"),
                body=result.body,
            )
            if stored:
                metrics.RAW_PAGES_STORED.labels(config.slug).inc()
                metrics.RAW_PAGE_BYTES.labels(config.slug).inc(len(result.body))

        # Shadow mode: a version bump runs the new config against the stored
        # active one — one fetch, two parses, storage always from active.
        store_config = config
        if self._shadow is not None:
            decision = await self._shadow.resolve(config)
            store_config = decision.store_config
            if decision.shadow_config is not None:
                await self._shadow.evaluate(
                    result.body or b"", decision.store_config, decision.shadow_config
                )

        extraction = await self._engine.extract(result.body or b"", store_config)
        records = build_records(extraction, store_config, result.url, fetched_at=now)

        state.content_hash = result.content_hash
        state.etag = result.etag
        state.last_modified = result.last_modified
        state.updated_at = now
        state.next_due_at = make_seed_due_at(store_config.crawl_interval_seconds, now)
        state.state = CrawlStateEnum.ACTIVE
        state.error_count = 0
        state.last_error = None

        if not records:
            # Nothing extracted: still advance the crawl state (the page may
            # legitimately have no items), the selector health already told us.
            await self._storage.upsert_state(state)
            log.warning("no_records_extracted", site=config.slug, url=result.url)
            return state

        report = await self._validator.validate(records, store_config, result.url)

        if report.action == ValidationAction.STORE:
            # Exact dedupe is enforced by the unique record_hash index;
            # already-known hashes are counted, not re-inserted.
            await self._storage.save_records(records, state)
            metrics.RECORDS_STORED.labels(store_config.slug).inc(len(records))
            log.info(
                "records_stored",
                site=store_config.slug,
                count=len(records),
                duplicates=report.is_duplicate,
                url=result.url,
            )
        else:
            await self._gate.handle(records, report, store_config.slug)
            await self._storage.upsert_state(state)

        return state
