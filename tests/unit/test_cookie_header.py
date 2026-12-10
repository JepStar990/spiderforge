"""Cookie-header computation for the static transport (RFC 6265 basics)."""

from __future__ import annotations

from spiderforge.contracts.models import AuthCookie
from spiderforge.http.fetcher import cookie_header

SITE = "https://shop.example.com/catalog/item"


def cookie(name: str, *, domain: str | None = None, path: str = "/") -> AuthCookie:
    return AuthCookie(name=name, value=f"v-{name}", domain=domain, path=path)


class TestCookieHeader:
    def test_domainless_cookie_binds_to_fetched_host(self) -> None:
        assert cookie_header(SITE, [cookie("session")]) == "session=v-session"

    def test_domainless_cookie_follows_the_site_jobs(self) -> None:
        """Domainless cookies bind to whatever URL the site config fetches
        (same scoping contract as config headers) — use a domain when the
        cookie must stay on one host."""
        assert cookie_header("https://other.example.com/x", [cookie("session")]) == (
            "session=v-session"
        )

    def test_exact_domain_match(self) -> None:
        assert (
            cookie_header(SITE, [cookie("session", domain="shop.example.com")])
            == "session=v-session"
        )
        assert (
            cookie_header(SITE, [cookie("session", domain="example.com")]) is None
        )

    def test_leading_dot_domain_matches_subdomains(self) -> None:
        cookies = [cookie("session", domain=".example.com")]
        assert (
            cookie_header(SITE, cookies) == "session=v-session"
        )
        assert (
            cookie_header("https://example.com/x", cookies) == "session=v-session"
        )
        assert cookie_header("https://evil-example.com/x", cookies) is None

    def test_path_scoping(self) -> None:
        scoped = cookie("pref", domain=".example.com", path="/account")
        assert cookie_header("https://shop.example.com/account/x", [scoped]) == "pref=v-pref"
        assert cookie_header(SITE, [scoped]) is None

    def test_multiple_matching_cookies_joined(self) -> None:
        cookies = [
            cookie("session", domain=".example.com"),
            cookie("pref", domain=".example.com", path="/catalog"),
            cookie("scoped", domain="other.example.com"),
        ]
        assert cookie_header(SITE, cookies) == "session=v-session; pref=v-pref"

    def test_no_matches_yields_none(self) -> None:
        assert cookie_header(SITE, [cookie("x", domain="other.example.com")]) is None
        assert cookie_header(SITE, []) is None
