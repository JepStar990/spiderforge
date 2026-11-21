"""CLI command tests that do not need Postgres: reset-crawl flow and guards."""

from __future__ import annotations

import argparse
from pathlib import Path

import pytest

from spiderforge.main import _reset_crawl, cmd_reset_crawl


class FakeStorage:
    def __init__(self, count: int) -> None:
        self._count = count
        self.cleared_slug: str | None = None

    async def count_crawl_state(self, site_slug: str) -> int:
        return self._count

    async def clear_crawl_state(self, site_slug: str) -> int:
        self.cleared_slug = site_slug
        return self._count


class TestResetCrawlFlow:
    async def test_no_state_is_a_noop(self, capsys: pytest.CaptureFixture[str]) -> None:
        storage = FakeStorage(count=0)
        await _reset_crawl(storage, "acme", assume_yes=True)
        assert storage.cleared_slug is None
        assert "nothing to do" in capsys.readouterr().out

    async def test_yes_flag_skips_prompt(self, capsys: pytest.CaptureFixture[str]) -> None:
        storage = FakeStorage(count=7)
        await _reset_crawl(storage, "acme", assume_yes=True)
        assert storage.cleared_slug == "acme"
        assert "cleared 7 crawl state row(s)" in capsys.readouterr().out

    async def test_prompt_decline_aborts(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("builtins.input", lambda _: "n")
        storage = FakeStorage(count=7)
        await _reset_crawl(storage, "acme", assume_yes=False)
        assert storage.cleared_slug is None
        assert "aborted" in capsys.readouterr().out

    async def test_prompt_confirm_clears(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        monkeypatch.setattr("builtins.input", lambda _: "y")
        storage = FakeStorage(count=7)
        await _reset_crawl(storage, "acme", assume_yes=False)
        assert storage.cleared_slug == "acme"
        assert "cleared 7 crawl state row(s)" in capsys.readouterr().out


class TestResetCrawlCommand:
    def test_unknown_slug_fails_before_touching_the_database(self, tmp_path: Path) -> None:
        (tmp_path / "acme.yaml").write_text(
            "slug: acme\n"
            "name: Acme\n"
            "base_url: https://acme.example.com\n"
            "urls: [https://acme.example.com/p/1]\n"
            "fields:\n"
            "  - {name: title, type: str, strategies: [{kind: css, selector: h1}]}\n"
        )
        args = argparse.Namespace(site="nope", yes=True, config_dir=str(tmp_path))
        with pytest.raises(SystemExit) as exc:
            cmd_reset_crawl(args)
        assert exc.value.code == 1
