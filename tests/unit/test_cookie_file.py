"""Netscape cookies.txt parsing and config-time auth resolution."""

from __future__ import annotations

import pytest

from spiderforge.config.cookie_file import load_netscape_cookie_file
from spiderforge.config.loader import load_site_config
from spiderforge.contracts.errors import ConfigError

VALID_SITE = """
slug: acme
name: Acme
version: 1
schema_version: 1
base_url: https://acme.example.com
urls:
  - https://acme.example.com/p/1
fields:
  - name: title
    type: str
    strategies:
      - kind: css
        selector: "h1"
"""

COOKIE_FILE = """# Netscape HTTP Cookie File
#HttpOnly_.example.com\tTRUE\t/\tTRUE\t0\tsession\tabc123
.example.com\tFALSE\t/account\tFALSE\t1770000000\tpref\tdark
"""


class TestLoadNetscapeCookieFile:
    def test_parses_cookies_and_skips_comments(self, tmp_path) -> None:
        path = tmp_path / "cookies.txt"
        path.write_text(COOKIE_FILE)
        cookies = load_netscape_cookie_file(path)
        assert [(c.name, c.value, c.domain, c.path) for c in cookies] == [
            ("session", "abc123", ".example.com", "/"),
            ("pref", "dark", ".example.com", "/account"),
        ]

    def test_empty_file_yields_nothing(self, tmp_path) -> None:
        path = tmp_path / "cookies.txt"
        path.write_text("")
        assert load_netscape_cookie_file(path) == []

    def test_missing_file_is_a_config_error(self, tmp_path) -> None:
        with pytest.raises(ConfigError, match="cannot read cookie file"):
            load_netscape_cookie_file(tmp_path / "nope.txt")

    def test_malformed_line_is_a_config_error(self, tmp_path) -> None:
        path = tmp_path / "cookies.txt"
        path.write_text("only-three\tfields\n")
        with pytest.raises(ConfigError, match=r":1: expected 7"):
            load_netscape_cookie_file(path)


class TestAuthConfigLoading:
    def _write_site(self, tmp_path, extra: str):
        path = tmp_path / "acme.yaml"
        path.write_text(VALID_SITE + extra)
        return path

    def test_cookie_file_is_resolved_and_merged(self, tmp_path) -> None:
        (tmp_path / "cookies.txt").write_text(COOKIE_FILE)
        site = self._write_site(
            tmp_path,
            """
auth:
  cookies:
    - name: inline
      value: "yes"
      domain: .acme.example.com
  cookie_file: cookies.txt
""",
        )
        cfg = load_site_config(site)
        assert cfg.auth is not None
        assert cfg.auth.cookie_file is None  # resolved at load time
        assert [(c.name, c.value) for c in cfg.auth.cookies] == [
            ("inline", "yes"),
            ("session", "abc123"),
            ("pref", "dark"),
        ]

    def test_missing_cookie_file_fails_loudly(self, tmp_path) -> None:
        site = self._write_site(tmp_path, "\nauth:\n  cookie_file: nope.txt\n")
        with pytest.raises(ConfigError, match="cannot read cookie file"):
            load_site_config(site)

    def test_login_without_requires_js_rejected(self, tmp_path) -> None:
        site = self._write_site(
            tmp_path,
            """
auth:
  login:
    login_url: https://acme.example.com/login
    username_env: ACME_USER
    password_env: ACME_PASS
    username_selector: "#username"
    password_selector: "#password"
    submit_selector: "button"
""",
        )
        with pytest.raises(ConfigError, match=r"auth\.login requires requires_js"):
            load_site_config(site)

    def test_page_actions_without_requires_js_rejected(self, tmp_path) -> None:
        site = self._write_site(
            tmp_path,
            """
page_actions:
  - kind: click
    selector: "#load-more"
""",
        )
        with pytest.raises(ConfigError, match="page_actions requires requires_js"):
            load_site_config(site)

    def test_page_actions_with_requires_js_loads(self, tmp_path) -> None:
        site = self._write_site(
            tmp_path,
            """
requires_js: true
page_actions:
  - kind: scroll
    selector: body
    count: 3
""",
        )
        cfg = load_site_config(site)
        assert len(cfg.page_actions) == 1
        assert cfg.page_actions[0].count == 3

    def test_login_with_requires_js_loads(self, tmp_path) -> None:
        site = self._write_site(
            tmp_path,
            """
requires_js: true
auth:
  login:
    login_url: https://acme.example.com/login
    username_env: ACME_USER
    password_env: ACME_PASS
    username_selector: "#username"
    password_selector: "#password"
    submit_selector: "button"
""",
        )
        cfg = load_site_config(site)
        assert cfg.auth is not None
        assert cfg.auth.login is not None
        assert cfg.auth.login.session_ttl_s == 900
