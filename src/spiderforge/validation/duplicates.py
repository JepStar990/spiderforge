"""Duplicate detection: content hashing and business keys."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Any

from spiderforge.contracts.models import ExtractionResult, ScrapedRecord, SiteConfig


def canonical_hash(payload: dict[str, Any]) -> str:
    """sha256 of the canonical JSON form — stable across key orderings."""
    canonical = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _jsonable(value: Any) -> Any:
    """Make a payload value JSON-serializable (datetime -> ISO string)."""
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, dict):
        return {k: _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    return value


def business_key(payload: dict[str, Any], config: SiteConfig) -> str | None:
    """Concatenated business-key fields, e.g. site-issued IDs."""
    key_fields = [f.name for f in config.fields if f.is_business_key]
    if not key_fields:
        return None
    parts = [str(payload.get(name, "")) for name in key_fields]
    if any(not p for p in parts):
        return None
    return "|".join(parts)


def build_records(
    extraction: ExtractionResult,
    config: SiteConfig,
    url: str,
    fetched_at: datetime | None = None,
) -> list[ScrapedRecord]:
    """Raw extraction items -> ScrapedRecords with identity fields."""
    fetched = fetched_at or datetime.now(UTC)
    records: list[ScrapedRecord] = []
    for item in extraction.items:
        payload = {k: _jsonable(v) for k, v in item.payload.items()}
        # Empty payloads are KEPT: the validator must see them so an
        # all-failed page is quarantined, never silently dropped.
        record = ScrapedRecord(
            site_slug=config.slug,
            url=url,
            fetched_at=fetched,
            payload=payload,
            field_sources=dict(item.field_sources),
            record_hash=canonical_hash(payload),
            business_key=business_key(payload, config),
        )
        records.append(record)
    return records
