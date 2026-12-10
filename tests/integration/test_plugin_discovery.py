"""End-to-end plugin discovery: parser plugin extends the frontier."""

from __future__ import annotations

from pathlib import Path

import httpx

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.extraction import PluginRegistry
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.plugin_discovery import PluginDiscovery
from spiderforge.queue import MemoryQueue
from spiderforge.storage import PostgresRepository
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: plugin-discovery-site
name: Plugin Discovery Site
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/page/links
crawl_interval_seconds: 3600
parser_plugin: tests.unit.fake_plugin.FrontierPlugin
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: css
        selector: "h1"
rate_limit:
  bucket: {rate: 100.0, burst: 50}
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
"""


class TestPluginDiscovery:
    async def test_plugin_urls_are_enqueued_and_crawled(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        content = SITE_YAML.replace("{base}", fixture_server.base_url)
        (tmp_path / "plugin-discovery-site.yaml").write_text(content)
        registry = SiteRegistry(tmp_path)

        queue = MemoryQueue()
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            plugin_discovery=PluginDiscovery(PluginRegistry(), repository, queue),
            concurrency=1,
        )

        hub = f"{fixture_server.base_url}/page/links"
        await worker.process(CrawlJob(site_slug="plugin-discovery-site", url=hub))

        # FrontierPlugin offers /page/hello and /page/mutable; both are new.
        assert await queue.size() == 2
        first = await queue.get()
        assert first is not None
        assert first.kind == "discover"
        assert first.url == f"{fixture_server.base_url}/page/hello"

        # The discovered job crawls and creates crawl state like any job.
        await worker.process(first)
        state = await repository.get_state(first.url)
        assert state is not None
        assert state.content_hash and len(state.content_hash) == 64

    async def test_no_plugin_site_is_untouched(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        content = SITE_YAML.replace("{base}", fixture_server.base_url)
        content = content.replace(
            "parser_plugin: tests.unit.fake_plugin.FrontierPlugin\n", ""
        )
        (tmp_path / "plugin-discovery-site.yaml").write_text(content)
        registry = SiteRegistry(tmp_path)

        queue = MemoryQueue()
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            plugin_discovery=PluginDiscovery(PluginRegistry(), repository, queue),
            concurrency=1,
        )

        hub = f"{fixture_server.base_url}/page/links"
        await worker.process(CrawlJob(site_slug="plugin-discovery-site", url=hub))
        assert await queue.size() == 0
