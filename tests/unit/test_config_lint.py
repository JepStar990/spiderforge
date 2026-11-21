"""Config lint: known-bad transform/type combinations must fail validation.

Regression for issue #12: a price_cents field with a price_to_cents
transform passed schema validation and stored prices 100x too high.
"""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from spiderforge.config.lint import KNOWN_BAD_TRANSFORM_TYPES, lint_site_config
from spiderforge.config.loader import load_site_config
from spiderforge.contracts.models import (
    FieldSpec,
    FieldType,
    SelectorStrategy,
    SiteConfig,
    TransformName,
    TransformSpec,
)
from spiderforge.main import cmd_validate_config

DOUBLE_MULTIPLY_YAML = """
slug: double-multiply
name: Double Multiply
version: 1
schema_version: 1
base_url: https://shop.example.com
urls:
  - https://shop.example.com/p/1
fields:
  - name: price
    type: price_cents
    required: true
    is_business_key: true
    strategies:
      - kind: jsonld
        selector: "offers.price | [0]"
        transforms:
          - name: price_to_cents
      - kind: css
        selector: ".price"
        transforms:
          - name: strip
          - name: price_to_cents
"""

CLEAN_YAML = """
slug: clean-site
name: Clean Site
version: 1
schema_version: 1
base_url: https://shop.example.com
urls:
  - https://shop.example.com/p/1
fields:
  - name: price
    type: price_cents
    required: true
    strategies:
      - kind: css
        selector: ".price"
        transforms:
          - name: strip
"""


def make_config(transform: TransformName, field_type: FieldType) -> SiteConfig:
    """A minimal config whose only field carries the given transform/type pair."""
    return SiteConfig(
        slug="lint-site",
        name="Lint Site",
        base_url="https://lint.example.com",
        urls=["https://lint.example.com/p/1"],
        fields=[
            FieldSpec(
                name="f",
                type=field_type,
                strategies=[
                    SelectorStrategy(
                        kind="css",
                        selector=".value",
                        transforms=[TransformSpec(name=transform)],
                    )
                ],
            )
        ],
    )


BAD_COMBOS = sorted(
    KNOWN_BAD_TRANSFORM_TYPES.keys(), key=lambda pair: (pair[0].value, pair[1].value)
)


@pytest.mark.parametrize(("transform", "field_type"), BAD_COMBOS)
def test_every_known_bad_combo_is_flagged(
    transform: TransformName, field_type: FieldType
) -> None:
    issues = lint_site_config(make_config(transform, field_type))
    assert len(issues) == 1
    assert issues[0].field == "f"
    assert issues[0].strategy_index == 0
    assert issues[0].transform == transform
    assert issues[0].field_type == field_type
    assert issues[0].problem  # every entry carries an explanation


def test_every_other_combo_is_clean() -> None:
    """The table must not over-flag: every combo outside it passes."""
    for transform in TransformName:
        for field_type in FieldType:
            if (transform, field_type) in KNOWN_BAD_TRANSFORM_TYPES:
                continue
            assert lint_site_config(make_config(transform, field_type)) == []


def test_only_the_offending_strategy_is_flagged() -> None:
    config = make_config(TransformName.STRIP, FieldType.PRICE_CENTS)
    config.fields[0].strategies.insert(
        0,
        SelectorStrategy(
            kind="jsonld",
            selector="offers.price",
            transforms=[TransformSpec(name=TransformName.PRICE_TO_CENTS)],
        ),
    )
    issues = lint_site_config(config)
    assert len(issues) == 1
    assert issues[0].strategy_index == 0


def test_price_to_cents_on_price_cents_regression(tmp_path: Path) -> None:
    """Issue #12: this YAML passes schema validation but corrupts stored prices."""
    path = tmp_path / "double-multiply.yaml"
    path.write_text(DOUBLE_MULTIPLY_YAML)
    config = load_site_config(path)  # schema validation alone does not reject it
    issues = lint_site_config(config)
    assert len(issues) == 2  # both strategies carry the double multiply
    assert all(i.transform == TransformName.PRICE_TO_CENTS for i in issues)
    assert all(i.field_type == FieldType.PRICE_CENTS for i in issues)
    assert all(i.field == "price" for i in issues)


def test_price_cents_type_without_multiplying_transform_is_clean() -> None:
    assert lint_site_config(make_config(TransformName.STRIP, FieldType.PRICE_CENTS)) == []


class TestValidateConfigCli:
    def test_lint_failure_fails_validate_config(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "bad.yaml").write_text(DOUBLE_MULTIPLY_YAML)
        args = argparse.Namespace(config=None, config_dir=str(tmp_path))
        with pytest.raises(SystemExit) as exc:
            cmd_validate_config(args)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "double-multiply" in err
        assert "price_to_cents" in err

    def test_clean_config_dir_passes(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        (tmp_path / "ok.yaml").write_text(CLEAN_YAML)
        args = argparse.Namespace(config=None, config_dir=str(tmp_path))
        cmd_validate_config(args)  # must not raise
        assert "OK" in capsys.readouterr().out

    def test_single_config_flag_also_lints(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        path = tmp_path / "bad.yaml"
        path.write_text(DOUBLE_MULTIPLY_YAML)
        args = argparse.Namespace(config=str(path), config_dir=None)
        with pytest.raises(SystemExit) as exc:
            cmd_validate_config(args)
        assert exc.value.code == 1
        err = capsys.readouterr().err
        assert "bad.yaml" in err
        assert "price_to_cents" in err
