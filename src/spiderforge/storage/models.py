"""ORM models — persisted state, records, quarantine, selector health.

Persistence is a mirror of the contracts: every runtime contract has exactly
one table, and mapping happens explicitly in the repository (never implicitly
in ORM magic).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import JSON, DateTime, Integer, LargeBinary, String, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

# JSONB on Postgres, generic JSON on SQLite — the same mapped column
# serves both backends with zero dialect branches in the models.
JsonDict = JSONB().with_variant(JSON(), "sqlite")


class Base(DeclarativeBase):
    pass


class CrawlStateRow(Base):
    """Incremental-crawl state per URL: validators, hash, schedule."""

    __tablename__ = "crawl_state"

    url: Mapped[str] = mapped_column(String(2048), primary_key=True)
    site_slug: Mapped[str] = mapped_column(String(64), index=True)
    state: Mapped[str] = mapped_column(String(16), default="active")
    etag: Mapped[str | None] = mapped_column(String(256))
    last_modified: Mapped[str | None] = mapped_column(String(128))
    content_hash: Mapped[str | None] = mapped_column(String(64))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now()
    )
    last_error: Mapped[str | None] = mapped_column(String(1024))
    error_count: Mapped[int] = mapped_column(Integer, default=0)
    next_due_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), index=True
    )


class RecordRow(Base):
    """A validated, stored record. record_hash is unique — content dedupe."""

    __tablename__ = "records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_slug: Mapped[str] = mapped_column(String(64), index=True)
    url: Mapped[str] = mapped_column(String(2048), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    payload: Mapped[dict[str, Any]] = mapped_column(JsonDict)
    field_sources: Mapped[dict[str, Any]] = mapped_column(JsonDict, default=dict)
    record_hash: Mapped[str] = mapped_column(String(64), unique=True)
    business_key: Mapped[str | None] = mapped_column(String(256), index=True)
    stable_key: Mapped[str | None] = mapped_column(String(256), index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class QuarantineRow(Base):
    """Records that failed validation — stored for audit, never shipped.

    One row per (site_slug, url): a re-quarantine on a later refresh
    updates the row in place rather than accumulating duplicates, so
    periodic re-crawls of perpetually-invalid URLs cannot bloat the table.
    """

    __tablename__ = "quarantine"
    __table_args__ = (
        UniqueConstraint("site_slug", "url", name="uq_quarantine_url"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_slug: Mapped[str] = mapped_column(String(64), index=True)
    url: Mapped[str] = mapped_column(String(2048), index=True)
    payload: Mapped[dict[str, Any]] = mapped_column(JsonDict)
    issues: Mapped[dict[str, Any]] = mapped_column(JsonDict, default=dict)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SelectorHealthRow(Base):
    """Per-selector-strategy health counters (anti-breakage)."""

    __tablename__ = "selector_health"
    __table_args__ = (
        UniqueConstraint("site_slug", "field", "strategy_index", name="uq_selector"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_slug: Mapped[str] = mapped_column(String(64))
    field: Mapped[str] = mapped_column(String(128))
    strategy_index: Mapped[int] = mapped_column(Integer)
    successes: Mapped[int] = mapped_column(Integer, default=0)
    failures: Mapped[int] = mapped_column(Integer, default=0)
    consecutive_failures: Mapped[int] = mapped_column(Integer, default=0)
    last_success_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now()
    )


class RawPageRow(Base):
    """Raw fetched bodies (HTML/JSON) retained for retroactive re-extraction.

    One row per content version of a URL: the (url, content_hash) unique
    constraint skips re-storing an identical body while keeping every
    distinct version. body is gzip-compressed; body_size records the
    uncompressed size so round-trips can be verified.
    """

    __tablename__ = "raw_pages"
    __table_args__ = (
        UniqueConstraint("url", "content_hash", name="uq_raw_page_version"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    site_slug: Mapped[str] = mapped_column(String(64), index=True)
    url: Mapped[str] = mapped_column(String(2048), index=True)
    fetched_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    content_hash: Mapped[str] = mapped_column(String(64))
    content_type: Mapped[str | None] = mapped_column(String(128))
    body_size: Mapped[int] = mapped_column(Integer)
    body: Mapped[bytes] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class SiteMetaRow(Base):
    """Per-site metadata: last seen schema fingerprint + config version.

    Drift detection compares the fingerprint; the version tells whether the
    change was an intentional, protocol-compliant config bump. The active
    config (as of last promotion) and shadow statistics live here too.
    """

    __tablename__ = "site_meta"

    site_slug: Mapped[str] = mapped_column(String(64), primary_key=True)
    schema_fingerprint: Mapped[str] = mapped_column(String(128))
    config_version: Mapped[int] = mapped_column(Integer, default=1)
    active_config: Mapped[dict[str, Any] | None] = mapped_column(JsonDict)
    shadow_stats: Mapped[dict[str, Any] | None] = mapped_column(JsonDict)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=func.now(), onupdate=func.now()
    )
