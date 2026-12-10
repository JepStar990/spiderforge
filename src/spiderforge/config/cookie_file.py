"""Netscape cookies.txt parsing — the standard cookie-file exchange format.

Parsed at config load time (never in the transport hot path): the site
config's ``auth.cookie_file`` is resolved, read, and merged into
``auth.cookies`` so the fetchers only ever see plain cookie models.

Format: one cookie per line, 7 tab-separated fields —
``domain flag path secure expiry name value``. ``#`` lines are comments
(including ``#HttpOnly_`` prefixes, which are stripped).
"""

from __future__ import annotations

from pathlib import Path

from spiderforge.contracts.errors import ConfigError
from spiderforge.contracts.models import AuthCookie

_FIELD_COUNT = 7


def load_netscape_cookie_file(path: Path) -> list[AuthCookie]:
    """Parse a Netscape cookies.txt file; ConfigError on any malformed line."""
    try:
        lines = path.read_text().splitlines()
    except OSError as exc:
        raise ConfigError(f"cannot read cookie file {path}: {exc}") from exc

    cookies: list[AuthCookie] = []
    for lineno, raw in enumerate(lines, start=1):
        line = raw.strip()
        # The HttpOnly prefix marks a comment-like line that still carries a
        # real cookie — strip it before the comment check.
        if line.startswith("#HttpOnly_"):
            line = line[len("#HttpOnly_") :]
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        if len(parts) != _FIELD_COUNT:
            raise ConfigError(
                f"{path}:{lineno}: expected {_FIELD_COUNT} tab-separated "
                f"fields, got {len(parts)}"
            )
        domain, _, cookie_path, _, _, name, value = parts
        if not name:
            raise ConfigError(f"{path}:{lineno}: cookie name must not be empty")
        cookies.append(
            AuthCookie(name=name, value=value, domain=domain, path=cookie_path)
        )
    return cookies
