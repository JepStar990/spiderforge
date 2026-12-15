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


# records.business_key / stable_key are varchar(256) — keys stay readable
# when short, collision-safe when overlong.
MAX_IDENTITY_KEY_CHARS = 256


def _bound_identity_key(key: str) -> str:
    """Keep the key readable when short; replace overlong keys with their
    sha256 (64 chars, deterministic) instead of truncating — truncation
    would merge distinct long values sharing a prefix."""
    if len(key) <= MAX_IDENTITY_KEY_CHARS:
        return key
    return hashlib.sha256(key.encode()).hexdigest()


def _concatenated_key(
    payload: dict[str, Any], config: SiteConfig, *, stable: bool
) -> str | None:
    """Concatenated identity fields; None when any part is missing or empty."""
    key_fields = [
        f.name for f in config.fields if (f.is_stable_key if stable else f.is_business_key)
    ]
    if not key_fields:
        return None
    parts = [str(payload.get(name, "")) for name in key_fields]
    if any(not p for p in parts):
        return None
    return _bound_identity_key("|".join(parts))


def business_key(payload: dict[str, Any], config: SiteConfig) -> str | None:
    """Concatenated business-key fields, e.g. site-issued IDs."""
    return _concatenated_key(payload, config, stable=False)


def stable_key(payload: dict[str, Any], config: SiteConfig) -> str | None:
    """Entity identity that survives URL changes (re-slugged deals).

    Built from the fields marked is_stable_key — e.g. a JSON-LD sku, or a
    slug-minus-date extracted from the canonical URL. Grouping records by
    stable_key gives cross-URL history (price over time) even when the
    site re-slugs the same product daily.
    """
    return _concatenated_key(payload, config, stable=True)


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
        if config.language:
            # Corpus-wide filterability: every stored record carries the
            # site's declared language. setdefault: a real extracted
            # field named "language" wins over the site tag.
            payload.setdefault("language", config.language)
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
            stable_key=stable_key(payload, config),
        )
        records.append(record)
    return records
