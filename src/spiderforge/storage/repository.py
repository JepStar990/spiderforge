"""The portable SQL repository — one implementation behind both backends.

``PostgresRepository`` and ``SQLiteRepository`` share this code; the only
dialect-specific behavior is the INSERT ... ON CONFLICT construct (both
dialects support the same upsert syntax, but each has its own SQLAlchemy
construct), the JSON existence test (the ``?`` operator on Postgres,
``IS NOT NULL`` on SQLite), and the ingestion_outbox existence check
(catalog lookup on Postgres, ``sqlite_master`` on SQLite) that gates
retention. Everything else is portable SQL.

Atomicity rules:
- ``save_records`` writes records + updated crawl state in ONE transaction.
- Dedupe is enforced by the unique record_hash index (on_conflict_do_nothing).
- Quarantine writes are their own transaction; bad data is auditable, never lost.
- Quarantine rows are unique per (site_slug, url) — re-quarantines upsert the
  existing row (on_conflict_do_update) instead of accumulating duplicates;
  batches carrying the same URL twice collapse to a single row.
"""

from __future__ import annotations

import gzip
import statistics
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from sqlalchemy import (
    BigInteger,
    Column,
    ColumnElement,
    CursorResult,
    MetaData,
    Numeric,
    String,
    Table,
    case,
    delete,
    exists,
    func,
    literal,
    select,
    text,
    update,
)
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.sql.dml import Insert

from spiderforge.contracts.errors import StorageError
from spiderforge.contracts.models import (
    CrawlState,
    CrawlStateEnum,
    ScrapedRecord,
    SiteConfig,
    ValidationReport,
)
from spiderforge.monitoring import logging as slog
from spiderforge.ports import SelectorHealthDelta
from spiderforge.storage.models import (
    CrawlStateRow,
    QuarantineRow,
    RawPageRow,
    RecordRow,
    SelectorHealthRow,
    SiteMetaRow,
)

log = slog.get_logger("repository")

# arachne's ingestion_outbox, reflected (not owned) by spiderforge —
# read-only. Retention keys on it: a raw page is deletable only when its
# outbox row is COMMITTED, i.e. the archive has the blob read-back verified.
_outbox_table = Table(
    "ingestion_outbox",
    MetaData(),
    Column("raw_pages_id", BigInteger),
    Column("status", String),
)


def _state_to_row(state: CrawlState) -> CrawlStateRow:
    return CrawlStateRow(
        url=state.url,
        site_slug=state.site_slug,
        state=state.state.value,
        etag=state.etag,
        last_modified=state.last_modified,
        content_hash=state.content_hash,
        updated_at=state.updated_at,
        last_error=state.last_error,
        error_count=state.error_count,
        next_due_at=state.next_due_at,
    )


def _row_to_state(row: CrawlStateRow) -> CrawlState:
    return CrawlState(
        url=row.url,
        site_slug=row.site_slug,
        state=CrawlStateEnum(row.state),
        etag=row.etag,
        last_modified=row.last_modified,
        content_hash=row.content_hash,
        updated_at=row.updated_at,
        last_error=row.last_error,
        error_count=row.error_count,
        next_due_at=row.next_due_at,
    )


def _state_values(row: CrawlStateRow) -> dict[str, object]:
    """The crawl_state column set, shared by the two upsert call sites."""
    return {
        "url": row.url,
        "site_slug": row.site_slug,
        "state": row.state,
        "etag": row.etag,
        "last_modified": row.last_modified,
        "content_hash": row.content_hash,
        "updated_at": row.updated_at,
        "last_error": row.last_error,
        "error_count": row.error_count,
        "next_due_at": row.next_due_at,
    }


class SqlRepository:
    """All persistence. One transaction per atomic unit of work."""

    def __init__(self, session_factory: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = session_factory
        # The dialect is read off the bound engine: Postgres and SQLite
        # share this implementation, anything else is rejected loudly.
        bind = session_factory.kw.get("bind")
        dialect = getattr(getattr(bind, "dialect", None), "name", None)
        # pg_insert / sqlite_insert share the core Insert API but live in
        # different dialect modules with incompatible signatures.
        self._insert: Any
        if dialect == "postgresql":
            self._insert = pg_insert
        elif dialect == "sqlite":
            self._insert = sqlite_insert
        else:
            raise StorageError(
                f"unsupported storage backend: {dialect!r} "
                "(expected postgresql or sqlite)"
            )
        self._is_postgres = dialect == "postgresql"

    def _payload_has_key(self, field: str) -> ColumnElement[bool]:
        """JSON key-existence test: ``?`` on Postgres, IS NOT NULL on SQLite.

        (Both casts: the with_variant column type reports ``Any`` here,
        but both expressions are well-typed boolean predicates.)
        """
        if self._is_postgres:
            return cast(ColumnElement[bool], RecordRow.payload.has_key(field))
        return cast(ColumnElement[bool], RecordRow.payload[field].is_not(None))

    # ------------------------------------------------------------ state

    async def get_state(self, url: str) -> CrawlState | None:
        async with self._sessions() as session:
            row = await session.get(CrawlStateRow, url)
            return _row_to_state(row) if row else None

    async def upsert_state(self, state: CrawlState) -> None:
        row = _state_to_row(state)
        async with self._sessions() as session:
            await session.execute(self._state_upsert_stmt(row))
            await session.commit()

    async def count_crawl_state(self, site_slug: str) -> int:
        """Number of crawl_state rows for a site — shown before a reset."""
        async with self._sessions() as session:
            count = await session.scalar(
                select(func.count())
                .select_from(CrawlStateRow)
                .where(CrawlStateRow.site_slug == site_slug)
            )
            return int(count or 0)

    async def clear_crawl_state(self, site_slug: str) -> int:
        """Delete every crawl_state row for a site; returns the count deleted.

        Dropping the rows also drops their etags and due dates, so the next
        scheduler tick seeds the configured URLs as discover jobs — a full
        re-crawl, not an incremental refresh.
        """
        count = await self.count_crawl_state(site_slug)
        if count:
            async with self._sessions() as session:
                await session.execute(
                    delete(CrawlStateRow).where(CrawlStateRow.site_slug == site_slug)
                )
                await session.commit()
        return count

    async def list_due(self, site_slug: str, now: datetime, limit: int) -> list[CrawlState]:
        async with self._sessions() as session:
            rows = (
                await session.execute(
                    select(CrawlStateRow)
                    .where(
                        CrawlStateRow.site_slug == site_slug,
                        CrawlStateRow.state == "active",
                        CrawlStateRow.next_due_at <= now,
                    )
                    .order_by(CrawlStateRow.next_due_at)
                    .limit(limit)
                )
            ).scalars()
            return [_row_to_state(row) for row in rows]

    def _state_upsert_stmt(self, row: CrawlStateRow) -> Insert:
        values = _state_values(row)
        return cast(
            Insert,
            self._insert(CrawlStateRow)
            .values(**values)
            .on_conflict_do_update(index_elements=["url"], set_=values),
        )

    # ------------------------------------------------------------ records

    async def save_records(self, records: list[ScrapedRecord], state: CrawlState) -> None:
        async with self._sessions() as session:
            stmt = self._insert(RecordRow).values(
                [
                    {
                        "site_slug": r.site_slug,
                        "url": r.url,
                        "fetched_at": r.fetched_at,
                        "payload": r.payload,
                        "field_sources": r.field_sources,
                        "record_hash": r.record_hash,
                        "business_key": r.business_key,
                        "stable_key": r.stable_key,
                    }
                    for r in records
                ]
            )
            await session.execute(
                stmt.on_conflict_do_nothing(index_elements=["record_hash"])
            )
            await session.execute(self._state_upsert_stmt(_state_to_row(state)))
            await session.commit()

    async def quarantine(
        self, records: list[ScrapedRecord], report: ValidationReport
    ) -> None:
        async with self._sessions() as session:
            issues = report.model_dump(mode="json")
            # Feeds can yield several records that share one URL (a wiki
            # onthisday day-feed returns many page_title records from the
            # same endpoint). The unique (site_slug, url) constraint makes
            # intra-batch duplicates fatal on Postgres ("ON CONFLICT DO
            # UPDATE command cannot affect row a second time"), so collapse
            # to one row per URL — first occurrence wins.
            seen: set[tuple[str, str]] = set()
            values: list[dict[str, Any]] = []
            for record in records:
                key = (record.site_slug, record.url)
                if key in seen:
                    continue
                seen.add(key)
                values.append(
                    {
                        "site_slug": record.site_slug,
                        "url": record.url,
                        "payload": record.payload,
                        "issues": issues,
                    }
                )
            stmt = self._insert(QuarantineRow).values(values)
            # Re-quarantines refresh the existing row: refresh cycles
            # re-validate the same URLs daily, and without the upsert each
            # cycle would append another duplicate per bad record.
            stmt = stmt.on_conflict_do_update(
                index_elements=["site_slug", "url"],
                set_={
                    "payload": stmt.excluded.payload,
                    "issues": stmt.excluded.issues,
                    "created_at": func.now(),
                },
            )
            await session.execute(stmt)
            await session.commit()

    # ------------------------------------------------------------ raw pages

    async def save_raw_page(
        self,
        site_slug: str,
        url: str,
        fetched_at: datetime,
        content_hash: str,
        content_type: str | None,
        body: bytes,
    ) -> bool:
        """Persist one raw fetched body, gzip-compressed at rest.

        The (url, content_hash) unique constraint makes re-storing an
        identical body a no-op — same bytes are never stored twice, but
        every distinct version of a page is kept.
        """
        async with self._sessions() as session:
            result = await session.execute(
                self._insert(RawPageRow)
                .values(
                    site_slug=site_slug,
                    url=url,
                    fetched_at=fetched_at,
                    content_hash=content_hash,
                    content_type=(content_type or "")[:128] or None,
                    body_size=len(body),
                    body=gzip.compress(body),
                )
                .on_conflict_do_nothing(index_elements=["url", "content_hash"])
            )
            await session.commit()
            return cast("CursorResult[Any]", result).rowcount == 1

    async def get_raw_page(
        self, url: str, content_hash: str
    ) -> tuple[bytes, str | None] | None:
        """(uncompressed body, content_type) for one stored version."""
        async with self._sessions() as session:
            row = (
                await session.execute(
                    select(RawPageRow).where(
                        RawPageRow.url == url,
                        RawPageRow.content_hash == content_hash,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            return (gzip.decompress(row.body), row.content_type)

    async def _outbox_available(self, session: AsyncSession) -> bool:
        """Whether ingestion_outbox exists and the role can read it.

        Retention is a no-op without it: a blind fetched_at delete would
        destroy raw pages the uploader has not archived yet. Postgres checks
        the catalog and privileges; SQLite checks sqlite_master (the table
        only exists in backends where the arachne trigger created it).
        """
        if self._is_postgres:
            return bool(
                await session.scalar(
                    select(
                        func.to_regclass("ingestion_outbox").is_not(None)
                        & func.has_table_privilege("ingestion_outbox", "SELECT")
                    )
                )
            )
        found = await session.scalar(
            text(
                "SELECT 1 FROM sqlite_master "
                "WHERE type = 'table' AND name = 'ingestion_outbox' LIMIT 1"
            )
        )
        return found is not None

    async def delete_raw_older_than(
        self, cutoff: datetime, limit: int = 5000
    ) -> int:
        """Retention cleanup — only invoked when raw_retention_days > 0.

        Keys on fetched_at: the age of the captured version, not of the row.
        Deletes only pages whose outbox row is COMMITTED — any-COMMITTED
        implies the archive holds a read-back verified blob and arachne's
        enqueue guards will never re-arm the row (see ADR-0005). The batch
        caps one tick's transaction so the initial backlog purge keeps its
        lock holds short while the worker inserts new raw pages.
        """
        async with self._sessions() as session:
            if not await self._outbox_available(session):
                log.warning(
                    "raw_retention_skip",
                    reason="ingestion_outbox missing or unreadable",
                )
                return 0
            candidates = (
                select(RawPageRow.id)
                .where(
                    RawPageRow.fetched_at < cutoff,
                    exists(
                        select(1)
                        .select_from(_outbox_table)
                        .where(
                            _outbox_table.c.raw_pages_id == RawPageRow.id,
                            _outbox_table.c.status == "COMMITTED",
                        )
                    ),
                )
                .order_by(RawPageRow.fetched_at)
                .limit(limit)
            )
            result = await session.execute(
                delete(RawPageRow).where(RawPageRow.id.in_(candidates))
            )
            await session.commit()
            return int(cast("CursorResult[Any]", result).rowcount or 0)

    async def record_selector_health_batch(
        self, entries: Sequence[SelectorHealthDelta]
    ) -> None:
        if not entries:
            return
        now = datetime.now(UTC)
        async with self._sessions() as session:
            for entry in entries:
                # #66: the old read-then-insert raced — two workers
                # first-touching the same selector could hit
                # UniqueViolationError (uq_selector) and crash the job.
                # Insert-if-absent, then increment in SQL so concurrent
                # updates are atomic statement-level operations. #88: the
                # increments are per-job aggregates, one write per key.
                insert_stmt = self._insert(SelectorHealthRow).values(
                    site_slug=entry.site_slug,
                    field=entry.field,
                    strategy_index=entry.strategy_index,
                    successes=0,
                    failures=0,
                    consecutive_failures=0,
                    updated_at=now,
                )
                insert_stmt = insert_stmt.on_conflict_do_nothing(
                    index_elements=["site_slug", "field", "strategy_index"]
                )
                await session.execute(insert_stmt)
                await session.execute(
                    update(SelectorHealthRow)
                    .where(
                        SelectorHealthRow.site_slug == entry.site_slug,
                        SelectorHealthRow.field == entry.field,
                        SelectorHealthRow.strategy_index == entry.strategy_index,
                    )
                    .values(
                        successes=SelectorHealthRow.successes + entry.successes,
                        failures=SelectorHealthRow.failures + entry.failures,
                        consecutive_failures=case(
                            (literal(entry.last_ok), 0),
                            else_=SelectorHealthRow.consecutive_failures
                            + entry.consecutive_delta,
                        ),
                        last_success_at=case(
                            (literal(entry.successes > 0), now),
                            else_=SelectorHealthRow.last_success_at,
                        ),
                        updated_at=now,
                    )
                )
            await session.commit()

    async def recent_field_stats(self, site_slug: str, field: str) -> tuple[int, int]:
        """(non_missing, total) over the last 24h — for fill-rate tracking."""
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        async with self._sessions() as session:
            total = await session.scalar(
                select(func.count())
                .select_from(RecordRow)
                .where(RecordRow.site_slug == site_slug, RecordRow.created_at >= cutoff)
            )
            non_missing = await session.scalar(
                select(func.count())
                .select_from(RecordRow)
                .where(
                    RecordRow.site_slug == site_slug,
                    RecordRow.created_at >= cutoff,
                    self._payload_has_key(field),
                )
            )
            return (int(non_missing or 0), int(total or 0))

    async def record_duplicate_seen(self, record_hash: str, site_slug: str) -> None:
        # Dedupe is enforced by the unique record_hash index at write time;
        # explicit duplicates are counted via the quarantine/duplicate path.
        return None

    async def known_hashes(
        self, site_slug: str, record_hashes: Sequence[str]
    ) -> set[str]:
        """Which of these hashes already exist — one query per batch, not
        one per record (issue #87)."""
        if not record_hashes:
            return set()
        async with self._sessions() as session:
            found = await session.scalars(
                select(RecordRow.record_hash).where(
                    RecordRow.site_slug == site_slug,
                    RecordRow.record_hash.in_(record_hashes),
                )
            )
            return set(found)

    async def recent_numeric_stats(
        self, site_slug: str, field: str
    ) -> tuple[float, float, int] | None:
        """(mean, stddev, count) of a numeric field over the last 24h."""
        cutoff = datetime.now(UTC) - timedelta(hours=24)
        async with self._sessions() as session:
            if not self._is_postgres:
                # SQLite has no stddev aggregate — the values are small in
                # this backend, so the deviation is computed in Python.
                values = (
                    await session.execute(
                        select(RecordRow.payload[field].as_string()).where(
                            RecordRow.site_slug == site_slug,
                            RecordRow.created_at >= cutoff,
                            self._payload_has_key(field),
                        )
                    )
                ).scalars().all()
                floats = [float(v) for v in values if v is not None]
                if not floats:
                    return None
                mean = sum(floats) / len(floats)
                std = statistics.stdev(floats) if len(floats) > 1 else 0.0
                return (mean, std, len(floats))

            row = (
                await session.execute(
                    select(
                        func.avg(func.cast(RecordRow.payload[field].as_string(), Numeric)),
                        func.stddev(func.cast(RecordRow.payload[field].as_string(), Numeric)),
                        func.count(),
                    ).where(
                        RecordRow.site_slug == site_slug,
                        RecordRow.created_at >= cutoff,
                        self._payload_has_key(field),
                    )
                )
            ).one()
            mean, std, count = row[0], row[1], int(row[2] or 0)
            if count == 0 or mean is None:
                return None
            return (float(mean), float(std or 0.0), count)

    # ------------------------------------------------------------ site meta

    async def get_site_meta(self, site_slug: str) -> tuple[str | None, int | None]:
        """(fingerprint, config_version) — both None when unseen."""
        async with self._sessions() as session:
            row = await session.get(SiteMetaRow, site_slug)
            if row is None:
                return (None, None)
            return (row.schema_fingerprint, row.config_version)

    async def set_site_meta(self, site_slug: str, fingerprint: str, version: int) -> None:
        async with self._sessions() as session:
            await self._upsert_site_meta(
                session,
                site_slug,
                schema_fingerprint=fingerprint,
                config_version=version,
            )
            await session.commit()

    async def get_active_config(self, site_slug: str) -> SiteConfig | None:
        """The promoted (active) site config, or None if never promoted."""
        async with self._sessions() as session:
            row = await session.get(SiteMetaRow, site_slug)
            if row is None or row.active_config is None:
                return None
            return SiteConfig.model_validate(row.active_config)

    async def set_active_config(self, site_slug: str, config: SiteConfig) -> None:
        """Promote a config to active (keeps existing fingerprint/version)."""
        async with self._sessions() as session:
            await self._upsert_site_meta(
                session,
                site_slug,
                config_version=config.version,
                active_config=config.model_dump(mode="json"),
            )
            await session.commit()

    async def get_shadow_stats(self, site_slug: str) -> dict[str, int]:
        async with self._sessions() as session:
            row = await session.get(SiteMetaRow, site_slug)
            if row is None or row.shadow_stats is None:
                return {}
            return {str(k): int(v) for k, v in row.shadow_stats.items()}

    async def set_shadow_stats(self, site_slug: str, stats: dict[str, int]) -> None:
        async with self._sessions() as session:
            await self._upsert_site_meta(
                session,
                site_slug,
                shadow_stats=dict(stats),
            )
            await session.commit()

    async def _upsert_site_meta(
        self, session: AsyncSession, site_slug: str, **values: object
    ) -> None:
        """Atomic INSERT ... ON CONFLICT DO UPDATE — concurrent workers must
        never race a read-then-insert into a unique violation."""
        values.setdefault("schema_fingerprint", "")
        values.setdefault("config_version", 1)
        stmt = (
            self._insert(SiteMetaRow)
            .values(site_slug=site_slug, **values)
            .on_conflict_do_update(index_elements=["site_slug"], set_=values)
        )
        await session.execute(stmt)


class PostgresRepository(SqlRepository):
    """The production backend — everything above, with ``?`` JSON checks."""


class SQLiteRepository(SqlRepository):
    """The lightweight backend — tests and small deployments, no server."""
