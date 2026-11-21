"""Semantic lint over loaded site configs.

Schema validation cannot see how a declared transform interacts with the
field's target type, so known-bad combinations slip through and corrupt
data silently: a ``price_to_cents`` transform on a ``price_cents`` field
multiplies by 100 twice and stores prices 100x too high.

``lint_site_config`` flags every known-bad pair. ``validate-config`` runs
it after schema validation and fails on any finding.
"""

from __future__ import annotations

from dataclasses import dataclass

from spiderforge.contracts.models import FieldType, SiteConfig, TransformName


@dataclass(frozen=True)
class ConfigLintIssue:
    """One transform/type combination that can never produce correct data."""

    field: str
    strategy_index: int
    transform: TransformName
    field_type: FieldType
    problem: str


# Known-bad (transform, field type) pairs. Each transform shapes its output
# string; the field's type coercion then re-interprets that string, and for
# these pairs the result is either silently wrong (corrupt values) or can
# never pass strict coercion (a permanently dead strategy).
KNOWN_BAD_TRANSFORM_TYPES: dict[tuple[TransformName, FieldType], str] = {
    # price_to_cents emits an integer string of cents.
    (TransformName.PRICE_TO_CENTS, FieldType.PRICE_CENTS):
        "the type coercion already multiplies by 100; the transform multiplies again, "
        "storing values 100x too high",
    (TransformName.PRICE_TO_CENTS, FieldType.DATETIME):
        "an integer string of cents parses as a year, never a timestamp",
    (TransformName.PRICE_TO_CENTS, FieldType.BOOL):
        "an integer string of cents can never be a bool; 0/1-cent prices silently "
        "coerce to False/True",
    (TransformName.PRICE_TO_CENTS, FieldType.URL):
        "an integer string of cents can never be a URL; this strategy can never extract",
    # to_int emits an integer string.
    (TransformName.TO_INT, FieldType.DATETIME):
        "'42' parses as the year 2042, never a timestamp",
    (TransformName.TO_INT, FieldType.URL):
        "an integer can never be a URL; this strategy can never extract",
    # to_float emits a decimal string.
    (TransformName.TO_FLOAT, FieldType.INT):
        "to_float always emits a decimal point and strict int coercion rejects it; "
        "this strategy can never extract",
    (TransformName.TO_FLOAT, FieldType.DATETIME):
        "'4.5' parses as November 4, never a timestamp",
    (TransformName.TO_FLOAT, FieldType.BOOL):
        "'0.0'/'1.0' are not bool words; this strategy can never extract",
    (TransformName.TO_FLOAT, FieldType.URL):
        "a decimal string can never be a URL; this strategy can never extract",
    # to_bool emits 'True' or 'False'.
    (TransformName.TO_BOOL, FieldType.INT):
        "'True'/'False' can never coerce to int; this strategy can never extract",
    (TransformName.TO_BOOL, FieldType.FLOAT):
        "'True'/'False' can never coerce to float; this strategy can never extract",
    (TransformName.TO_BOOL, FieldType.PRICE_CENTS):
        "'True'/'False' can never coerce to price_cents; this strategy can never extract",
    (TransformName.TO_BOOL, FieldType.DATETIME):
        "'True'/'False' can never coerce to datetime; this strategy can never extract",
    (TransformName.TO_BOOL, FieldType.URL):
        "'True'/'False' can never coerce to url; this strategy can never extract",
    # iso_date emits an ISO 8601 timestamp.
    (TransformName.ISO_DATE, FieldType.INT):
        "an ISO timestamp can never coerce to int; this strategy can never extract",
    (TransformName.ISO_DATE, FieldType.FLOAT):
        "an ISO timestamp can never coerce to float; this strategy can never extract",
    (TransformName.ISO_DATE, FieldType.PRICE_CENTS):
        "an ISO timestamp can never coerce to price_cents; this strategy can never extract",
    (TransformName.ISO_DATE, FieldType.BOOL):
        "an ISO timestamp can never coerce to bool; this strategy can never extract",
    (TransformName.ISO_DATE, FieldType.URL):
        "an ISO timestamp can never coerce to url; this strategy can never extract",
}


def lint_site_config(config: SiteConfig) -> list[ConfigLintIssue]:
    """Flag every known-bad transform/type combination in a site config."""
    issues: list[ConfigLintIssue] = []
    for field in config.fields:
        for index, strategy in enumerate(field.strategies):
            for transform in strategy.transforms:
                problem = KNOWN_BAD_TRANSFORM_TYPES.get((transform.name, field.type))
                if problem is not None:
                    issues.append(
                        ConfigLintIssue(
                            field=field.name,
                            strategy_index=index,
                            transform=transform.name,
                            field_type=field.type,
                            problem=problem,
                        )
                    )
    return issues
