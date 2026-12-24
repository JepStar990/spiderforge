"""Component ports — Protocols that define the seams between layers.

Every cross-layer dependency goes through a Protocol, never a concrete class.
That is what makes the transport seam reversible (the proxy layer from ADR
0004 rides inside the fetchers — the ``Fetcher`` seam itself is unchanged)
and makes the queue and storage backends swappable (memory vs arq, postgres
vs sqlite).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol

from spiderforge.contracts.models import (
    CrawlJob,
    CrawlState,
    FetchRequest,
    FetchResult,
    ScrapedRecord,
    SiteConfig,
    ValidationReport,
)


@dataclass(frozen=True)
class SelectorHealthDelta:
    """Aggregated selector outcomes for one (site, field, strategy) key.

    ``successes``/``failures`` are plain increments. ``consecutive_delta`` is
    the net change to the persisted consecutive-failure streak this batch
    produced (0 when the batch ended with a success — that resets the
    streak). Computed by the tracker, applied atomically by the repository
    (issue #88).
    """

    site_slug: str
    field: str
    strategy_index: int
    successes: int
    failures: int
    last_ok: bool
    consecutive_delta: int


class QueueBackend(Protocol):
    """Job queue. In-process implementation is the default; arq is the
    distributed implementation.

    ``browser`` on put() routes requires_js jobs to the browser queue in
    arq mode (two-queue design); the memory backend ignores it.
    """

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None: ...
    async def get(self) -> CrawlJob | None: ...
    async def ack(self, job: CrawlJob) -> None: ...
    async def nack(self, job: CrawlJob, delay_s: float) -> None: ...
    async def size(self) -> int: ...
    async def oldest_job_age(self) -> float | None:
        """Age in seconds of the oldest queued job, or None when empty or
        unmeasurable (drives the queue-age gauge for the expiry policy)."""


class StorageRepository(Protocol):
    """All persistence. One transaction per atomic unit of work."""

    async def get_state(self, url: str) -> CrawlState | None: ...
    async def upsert_state(self, state: CrawlState) -> None: ...
    async def save_records(self, records: list[ScrapedRecord], state: CrawlState) -> None:
        """Records + updated crawl state in one transaction."""
    async def quarantine(
        self, records: list[ScrapedRecord], report: ValidationReport
    ) -> None: ...
    async def record_selector_health_batch(self, entries: Sequence[SelectorHealthDelta]) -> None:
        """Persist aggregated selector outcomes — one write per
        (site, field, strategy) key per job, not one per item (issue #88)."""
    async def recent_field_stats(self, site_slug: str, field: str) -> tuple[int, int]:
        """(non_missing, total) over the recent window for fill-rate tracking."""
    async def record_duplicate_seen(self, record_hash: str, site_slug: str) -> None: ...
    async def count_crawl_state(self, site_slug: str) -> int:
        """Number of crawl_state rows for a site — shown before a reset."""
    async def clear_crawl_state(self, site_slug: str) -> int:
        """Delete all crawl_state rows for a site; returns the count deleted."""
    async def list_due(self, site_slug: str, now: datetime, limit: int) -> list[CrawlState]:
        """Active states whose next_due_at has passed, for the scheduler."""
    async def known_hashes(self, site_slug: str, record_hashes: Sequence[str]) -> set[str]:
        """Which of these content hashes are already stored for the site?

        Batched: one query for the whole record set instead of one per
        record (issue #87 — a 634-item day-feed used to issue 634 SELECTs).
        """
    async def recent_numeric_stats(
        self, site_slug: str, field: str
    ) -> tuple[float, float, int] | None:
        """24h (mean, stddev, count) baseline for a numeric field."""
    async def get_site_meta(self, site_slug: str) -> tuple[str | None, int | None]:
        """(fingerprint, config_version) — both None when unseen."""
    async def set_site_meta(self, site_slug: str, fingerprint: str, version: int) -> None: ...
    async def get_active_config(self, site_slug: str) -> SiteConfig | None:
        """The promoted (active) site config, or None if never promoted."""
    async def set_active_config(self, site_slug: str, config: SiteConfig) -> None: ...
    async def get_shadow_stats(self, site_slug: str) -> dict[str, int]: ...
    async def set_shadow_stats(self, site_slug: str, stats: dict[str, int]) -> None: ...
    async def save_raw_page(
        self,
        site_slug: str,
        url: str,
        fetched_at: datetime,
        content_hash: str,
        content_type: str | None,
        body: bytes,
    ) -> bool:
        """Persist one raw fetched body (compressed at rest). False when this
        (url, content_hash) version already exists — no data is duplicated."""
    async def get_raw_page(
        self, url: str, content_hash: str
    ) -> tuple[bytes, str | None] | None:
        """(uncompressed body, content_type) for a stored version, or None."""
    async def delete_raw_older_than(self, cutoff: datetime, limit: int = 5000) -> int:
        """Retention cleanup: drop archived raw pages stored before cutoff;
        at most ``limit`` rows per call. Returns the count deleted."""


class CrawlStateLookup(Protocol):
    """The narrow storage surface discovery needs: is this URL already known?

    Both link discovery and plugin discovery take this instead of the full
    repository, which keeps them testable without a database.
    """

    async def get_state(self, url: str) -> CrawlState | None: ...


class RateLimiter(Protocol):
    """Per-domain admission control: token bucket + AIMD + circuit breaker."""

    async def acquire(self, domain: str) -> None: ...
    async def release(
        self,
        domain: str,
        ok: bool,
        status_code: int | None,
        latency_ms: float,
    ) -> None: ...
    def capacity(self, domain: str) -> int: ...


class Fetcher(Protocol):
    """Fetch a single URL. StaticFetcher (httpx) and PlaywrightFetcher
    implement this; a proxy implementation could join later without changes."""

    async def fetch(self, request: FetchRequest) -> FetchResult: ...


class ExtractorEngine(Protocol):
    """HTML -> raw records via the config-declared strategy chain."""

    async def extract(self, html: bytes, config: SiteConfig) -> list[dict[str, object]]:
        """Returns validated-shape dicts; health events reported internally."""


class Validator(Protocol):
    """Enforce the data contract on a batch; produce the gate verdict."""

    async def validate(
        self,
        records: list[ScrapedRecord],
        config: SiteConfig,
        fetched_url: str,
    ) -> ValidationReport:
        """Validate a batch from one URL fetch."""


# --------------------------------------------------------------------------- #


class Ports(Protocol):
    """Bundle of all infrastructure ports handed to the pipeline."""

    @property
    def queue(self) -> QueueBackend: ...
    @property
    def storage(self) -> StorageRepository: ...
    @property
    def rate_limiter(self) -> RateLimiter: ...
    @property
    def static_fetcher(self) -> Fetcher: ...
    @property
    def browser_fetcher(self) -> Fetcher: ...
