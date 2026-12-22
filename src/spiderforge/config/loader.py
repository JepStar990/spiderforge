"""YAML -> SiteConfig loading with strict validation and useful errors."""

from __future__ import annotations

from pathlib import Path

import yaml

from spiderforge.config.cookie_file import load_netscape_cookie_file
from spiderforge.contracts.errors import ConfigError, ConfigSchemaVersionError
from spiderforge.contracts.models import SiteConfig


def load_site_config(path: Path) -> SiteConfig:
    """Load and strictly validate one site config file."""
    try:
        raw = yaml.safe_load(path.read_text())
    except yaml.YAMLError as exc:  # pragma: no cover - yaml error branch
        raise ConfigError(f"invalid YAML in {path}: {exc}") from exc
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise ConfigError(f"{path}: top-level structure must be a mapping")

    schema_version = raw.get("schema_version", 1)
    if schema_version != 1:
        raise ConfigSchemaVersionError(
            f"{path}: schema_version {schema_version!r} is not supported by this build"
        )

    try:
        config = SiteConfig.model_validate(raw)
    except Exception as exc:  # pydantic.ValidationError or ValueError
        raise ConfigError(f"invalid site config {path}: {exc}") from exc

    # Sanity: a site must name at least one target source (explicit URLs,
    # a sitemap, a feed, or a GDELT block whose articles become the crawl
    # frontier).
    if (
        not config.urls
        and not config.sitemap_urls
        and not config.feed_urls
        and config.gdelt is None
    ):
        raise ConfigError(f"{path}: no urls/sitemap_urls/feed_urls/gdelt declared")

    if config.feed_extract and not config.feed_urls:
        # feed_extract records come from entry metadata — there must be a
        # feed whose entries become the crawl frontier.
        raise ConfigError(f"{path}: feed_extract requires feed_urls")

    if config.gdelt is not None and config.feed_extract:
        # GDELT sites always metadata-extract; the flag would be a lie.
        raise ConfigError(
            f"{path}: gdelt sites always metadata-extract; "
            "feed_extract must not be set"
        )

    if config.page_actions and not config.requires_js:
        # Page actions run in the browser only — silently ignoring them on
        # a static-fetched site would hide a broken config.
        raise ConfigError(f"{path}: page_actions requires requires_js: true")

    if config.auth is not None:
        # A login flow is a browser interaction — the static fetcher has no
        # way to run it, so the combination is always a config mistake.
        if config.auth.login is not None and not config.requires_js:
            raise ConfigError(f"{path}: auth.login requires requires_js: true")
        if config.auth.cookie_file is not None:
            # Resolve relative to the config file, then merge into the
            # inline cookies so the transport never reads the filesystem.
            cookie_path = Path(config.auth.cookie_file)
            if not cookie_path.is_absolute():
                cookie_path = path.parent / cookie_path
            config.auth.cookies = [
                *config.auth.cookies,
                *load_netscape_cookie_file(cookie_path),
            ]
            config.auth.cookie_file = None

    return config


def load_all_sites(config_dir: Path) -> dict[str, SiteConfig]:
    """Load every *.yaml in the config dir, keyed by slug.

    Fails loudly if any file is invalid — one bad config must never be
    silently skipped (that is exactly how silent failures start).
    """
    if not config_dir.is_dir():
        raise ConfigError(f"config dir does not exist: {config_dir}")

    sites: dict[str, SiteConfig] = {}
    for path in sorted(config_dir.glob("*.yaml")):
        config = load_site_config(path)
        if config.slug in sites:
            raise ConfigError(f"duplicate site slug {config.slug!r} ({path})")
        sites[config.slug] = config
    return sites
