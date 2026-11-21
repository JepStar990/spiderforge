"""End-to-end link discovery: hub page -> discover jobs -> crawled."""

from __future__ import annotations

from pathlib import Path

import httpx

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.discovery import LinkDiscovery
from spiderforge.queue import MemoryQueue
from spiderforge.storage import PostgresRepository
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: discovery-site
name: Discovery Site
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/page/links
crawl_interval_seconds: 3600
discovery:
  link_selector: "a[href]"
  allow:
    - "*/page/*"
  deny:
    - "*/missing"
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


class TestLinkDiscovery:
    async def test_hub_page_enqueues_and_crawls_discovered_links(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        content = SITE_YAML.replace("{base}", fixture_server.base_url)
        (tmp_path / "discovery-site.yaml").write_text(content)
        registry = SiteRegistry(tmp_path)

        queue = MemoryQueue()
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            discovery=LinkDiscovery(repository, queue),
            concurrency=1,
        )

        hub = f"{fixture_server.base_url}/page/links"
        await worker.process(CrawlJob(site_slug="discovery-site", url=hub))

        # One new URL: /page/hello (the duplicate link and off-site link are
        # dropped, /missing is denied).
        assert await queue.size() == 1
        job = await queue.get()
        assert job is not None
        assert job.kind == "discover"
        assert job.url == f"{fixture_server.base_url}/page/hello"

        # The discovered job crawls and creates crawl state like any job.
        await worker.process(job)
        state = await repository.get_state(job.url)
        assert state is not None
        assert state.content_hash and len(state.content_hash) == 64
