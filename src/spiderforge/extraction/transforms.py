"""Declared transforms and strict type coercion.

Transforms run on raw strings in declared order; coercion happens AFTER
transforms and is strict — a coercion failure counts as a strategy failure
(drives selector health), never a silent default.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from dateutil import parser as dateparser

from spiderforge.contracts.models import FieldType, TransformName, TransformSpec

_TRUE_WORDS = {"true", "1", "yes", "y"}
_FALSE_WORDS = {"false", "0", "no", "n", ""}


def apply_transform(value: str, spec: TransformSpec) -> str:
    """Apply one declared transform. Raises ValueError on invalid input."""
    name = spec.name
    if name == TransformName.STRIP:
        return value.strip()
    if name == TransformName.LOWER:
        return value.lower()
    if name == TransformName.UPPER:
        return value.upper()
    if name == TransformName.TO_INT:
        return str(int(value.strip()))
    if name == TransformName.TO_FLOAT:
        return str(float(value.strip()))
    if name == TransformName.TO_BOOL:
        return str(_parse_bool(value.strip()))
    if name == TransformName.PRICE_TO_CENTS:
        return str(_price_to_cents(value))
    if name == TransformName.ISO_DATE:
        return _iso_date(value)
    if name == TransformName.SPLIT_FIRST:
        separator = spec.args[0] if spec.args else ","
        return value.split(separator)[0].strip()
    if name == TransformName.REGEX_EXTRACT:
        if not spec.args:
            raise ValueError("regex_extract requires a pattern argument")
        match = re.search(spec.args[0], value)
        if match is None:
            raise ValueError(f"regex {spec.args[0]!r} did not match")
        return match.group(1)
    raise ValueError(f"unknown transform: {name}")


def apply_transforms(value: str, specs: list[TransformSpec]) -> str:
    for spec in specs:
        value = apply_transform(value, spec)
    return value


def coerce_field(value: str, field_type: FieldType) -> object:
    """Strictly coerce the transformed string into the field's target type."""
    stripped = value.strip()
    if field_type == FieldType.STR:
        return value
    if field_type == FieldType.INT:
        return int(stripped)
    if field_type == FieldType.FLOAT:
        return float(stripped)
    if field_type == FieldType.BOOL:
        return _parse_bool(stripped)
    if field_type == FieldType.PRICE_CENTS:
        return _price_to_cents(stripped)
    if field_type == FieldType.DATETIME:
        return _parse_datetime(stripped)
    if field_type == FieldType.URL:
        parsed = urlparse(stripped)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError(f"not a URL: {value!r}")
        return stripped
    raise ValueError(f"unknown field type: {field_type}")


def _parse_bool(value: str) -> bool:
    lowered = value.lower()
    if lowered in _TRUE_WORDS:
        return True
    if lowered in _FALSE_WORDS:
        return False
    raise ValueError(f"not a boolean: {value!r}")


def _price_to_cents(value: str) -> int:
    cleaned = re.sub(r"[^\d.,-]", "", value.strip()).replace(",", "")
    try:
        return int(Decimal(cleaned) * 100)
    except InvalidOperation as exc:
        raise ValueError(f"not a price: {value!r}") from exc


def _iso_date(value: str) -> str:
    dt = _parse_datetime(value)
    return dt.isoformat()


def _parse_datetime(value: str) -> datetime:
    dt = dateparser.parse(value)
    if dt is None:
        raise ValueError(f"not a date: {value!r}")
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)  # assume UTC when the site omits a zone
    return dt
