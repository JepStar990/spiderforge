"""Transforms and strict coercion — every declared transform, every type."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from spiderforge.contracts.models import FieldType, TransformName, TransformSpec
from spiderforge.extraction.transforms import (
    apply_transform,
    apply_transforms,
    coerce_field,
)


def t(name: TransformName, *args: str) -> TransformSpec:
    return TransformSpec(name=name, args=list(args))


class TestTransforms:
    def test_strip(self) -> None:
        assert apply_transform("  hello  ", t(TransformName.STRIP)) == "hello"

    def test_lower_upper(self) -> None:
        assert apply_transform("MiXeD", t(TransformName.LOWER)) == "mixed"
        assert apply_transform("MiXeD", t(TransformName.UPPER)) == "MIXED"

    def test_to_int(self) -> None:
        assert apply_transform("  42 ", t(TransformName.TO_INT)) == "42"
        with pytest.raises(ValueError):
            apply_transform("abc", t(TransformName.TO_INT))

    def test_to_float(self) -> None:
        assert apply_transform("3.14", t(TransformName.TO_FLOAT)) == "3.14"

    def test_to_bool(self) -> None:
        assert apply_transform("yes", t(TransformName.TO_BOOL)) == "True"
        assert apply_transform("0", t(TransformName.TO_BOOL)) == "False"
        with pytest.raises(ValueError):
            apply_transform("perhaps", t(TransformName.TO_BOOL))

    def test_price_to_cents(self) -> None:
        assert apply_transform("$1,234.56", t(TransformName.PRICE_TO_CENTS)) == "123456"
        assert apply_transform("49.50", t(TransformName.PRICE_TO_CENTS)) == "4950"
        with pytest.raises(ValueError):
            apply_transform("free", t(TransformName.PRICE_TO_CENTS))

    def test_iso_date(self) -> None:
        out = apply_transform("Jan 15, 2026", t(TransformName.ISO_DATE))
        assert out.startswith("2026-01-15")
        with pytest.raises(ValueError):
            apply_transform("not a date", t(TransformName.ISO_DATE))

    def test_split_first(self) -> None:
        assert apply_transform("a, b, c", t(TransformName.SPLIT_FIRST, ",")) == "a"
        assert apply_transform("a | b", t(TransformName.SPLIT_FIRST, "|")) == "a"

    def test_regex_extract(self) -> None:
        spec = t(TransformName.REGEX_EXTRACT, r"(\d+)")
        assert apply_transform("page 42 of 100", spec) == "42"
        with pytest.raises(ValueError):
            apply_transform("nothing here", spec)

    def test_pipeline_order(self) -> None:
        specs = [t(TransformName.STRIP), t(TransformName.LOWER)]
        assert apply_transforms("  HELLO  ", specs) == "hello"


class TestCoerceField:
    def test_str(self) -> None:
        assert coerce_field("hello", FieldType.STR) == "hello"

    def test_int_strict(self) -> None:
        assert coerce_field("42", FieldType.INT) == 42
        with pytest.raises(ValueError):
            coerce_field("4.5", FieldType.INT)

    def test_float(self) -> None:
        assert coerce_field("4.5", FieldType.FLOAT) == 4.5

    def test_bool(self) -> None:
        assert coerce_field("true", FieldType.BOOL) is True
        assert coerce_field("No", FieldType.BOOL) is False
        with pytest.raises(ValueError):
            coerce_field("maybe", FieldType.BOOL)

    def test_price_cents(self) -> None:
        assert coerce_field("$12.99", FieldType.PRICE_CENTS) == 1299

    def test_datetime(self) -> None:
        out = coerce_field("2026-01-15", FieldType.DATETIME)
        assert isinstance(out, datetime)
        assert out.tzinfo == UTC

    def test_url(self) -> None:
        assert coerce_field("https://x.com/a", FieldType.URL) == "https://x.com/a"
        with pytest.raises(ValueError):
            coerce_field("not-a-url", FieldType.URL)
