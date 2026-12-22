"""Plugin discovery — parser plugins can extend the crawl frontier.

When a site's ``parser_plugin`` implements ``discover_urls``, the worker
asks it for extra URLs after every processed page. This is the escape
hatch for sites whose navigation cannot be expressed with link selectors
(exotic pagination, JS-built sibling links). The frontier guardrails are
identical to link discovery: same-site http(s) only, fragments stripped,
duplicates dropped, and URLs already known to ``crawl_state`` are never
re-enqueued. The site's rate limit applies when those jobs are fetched,
so plugin discovery never changes how politely a site is crawled.

Plugin-supplied URLs are NOT matched against the ``discovery:``
allow/deny globs — the plugin is trusted site-specific code; the frontier
still never leaves the site's effective domains.
"""

from __future__ import annotations

from urllib.parse import urldefrag, urljoin, urlparse

from spiderforge.contracts.models import CrawlJob, FetchResult, SiteConfig
from spiderforge.extraction.plugins import PluginRegistry
from spiderforge.extraction.strategies import ParsedPage
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.ports import CrawlStateLookup, QueueBackend

log = slog.get_logger("pipeline")

_SCHEMES = {"http", "https"}


class PluginDiscovery:
    def __init__(
        self,
        plugins: PluginRegistry,
        storage: CrawlStateLookup,
        queue: QueueBackend,
    ) -> None:
        self._plugins = plugins
        self._storage = storage
        self._queue = queue

    async def discover(self, result: FetchResult, config: SiteConfig) -> int:
        """Ask the site's parser plugin for frontier URLs; returns the count
        enqueued. No plugin configured (or none loaded) = nothing to do."""
        if result.body is None or config.parser_plugin is None:
            return 0
        plugin = self._plugins.get_for_strategy(config.parser_plugin)
        if plugin is None:
            return 0  # load failure already logged by the registry
        page = ParsedPage(result.body)
        discovered = plugin.discover_urls(page, config)
        if not discovered:
            return 0

        seen: set[str] = set()
        enqueued = 0
        for href in discovered:
            href = href.strip()
            if not href:
                continue
            absolute, _ = urldefrag(urljoin(result.url, href))
            if not absolute:
                continue
            if not self._followable(absolute, config) or absolute in seen:
                continue
            seen.add(absolute)
            if await self._storage.get_state(absolute) is not None:
                continue
            await self._queue.put(
                CrawlJob(
                    site_slug=config.slug, url=absolute, kind="discover",
                ),
                browser=config.requires_js,
            )
            enqueued += 1

        if enqueued:
            metrics.DISCOVERED_LINKS.labels(config.slug).inc(enqueued)
            log.info(
                "links_discovered",
                site=config.slug,
                page=result.url,
                enqueued=enqueued,
                via="plugin",
            )
        return enqueued

    @staticmethod
    def _followable(url: str, config: SiteConfig) -> bool:
        """Same-site http(s) URL — the one boundary plugin URLs cannot cross."""
        parsed = urlparse(url)
        if parsed.scheme not in _SCHEMES:
            return False
        return (parsed.hostname or "") in config.effective_domains()
