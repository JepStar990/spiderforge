"""In-memory site registry with hot reload.

The registry is the single access point for site configs at runtime. It
supports reloading from disk (used by the scheduler's drift watcher) so a
config edit can take effect without a worker restart.
"""

from __future__ import annotations

import logging
from pathlib import Path

from spiderforge.config.loader import load_all_sites
from spiderforge.contracts.models import SiteConfig

logger = logging.getLogger(__name__)


class SiteRegistry:
    def __init__(self, config_dir: Path) -> None:
        self._config_dir = Path(config_dir)
        self._sites: dict[str, SiteConfig] = load_all_sites(self._config_dir)

    def get(self, slug: str) -> SiteConfig:
        return self._sites[slug]

    def all(self) -> dict[str, SiteConfig]:
        return dict(self._sites)

    def reload(self) -> None:
        """Reload from disk; logs which sites were added/removed/changed."""
        before = self._sites
        after = load_all_sites(self._config_dir)
        added = set(after) - set(before)
        removed = set(before) - set(after)
        changed = {
            slug
            for slug in set(after) & set(before)
            if after[slug] != before[slug]
        }
        if added or removed or changed:
            logger.info(
                "registry.reload: added=%s removed=%s changed=%s",
                sorted(added),
                sorted(removed),
                sorted(changed),
            )
        self._sites = after
