"""End-to-end sitemap ingestion: declared sitemap -> discover jobs -> crawled."""

from __future__ import annotations

from pathlib import Path

import httpx

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker, Scheduler
from spiderforge.pipeline.sitemaps import SitemapIngestion
from spiderforge.queue import MemoryQueue
from spiderforge.storage import PostgresRepository
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: sitemap-site
name: Sitemap Site
version: 1
schema_version: 1
base_url: {base}
allowed_domains: ["127.0.0.1"]
sitemap_urls:
  - {base}/sitemap.xml
crawl_interval_seconds: 3600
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


class TestSitemapIngestion:
    async def test_scheduler_expands_sitemap_and_seeds_jobs(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "sitemap-site.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()

        scheduler = Scheduler(
            registry,
            queue,
            repository,
            sitemaps=SitemapIngestion(http_client, repository, queue),
        )
        seeded = await scheduler.seed_sites()
        assert seeded == 2
        urls = [job.url for job in (await queue.get(), await queue.get()) if job]
        assert set(urls) == {
            f"{fixture_server.base_url}/page/hello",
            f"{fixture_server.base_url}/page/mutable",
        }

        # The discovered jobs crawl like any other job.
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            concurrency=1,
        )
        await worker.process(CrawlJob(site_slug="sitemap-site", url=urls[0]))
        state = await repository.get_state(urls[0])
        assert state is not None
        assert state.content_hash

    async def test_second_tick_does_not_reenqueue(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        (tmp_path / "sitemap-site.yaml").write_text(
            SITE_YAML.replace("{base}", fixture_server.base_url)
        )
        registry = SiteRegistry(tmp_path)
        queue = MemoryQueue()
        scheduler = Scheduler(
            registry,
            queue,
            repository,
            sitemaps=SitemapIngestion(http_client, repository, queue),
        )
        assert await scheduler.seed_sites() == 2
        # Both URLs now have state after crawling them once (MemoryQueue
        # blocks on get() when empty, so process exactly the two jobs).
        worker = CrawlWorker(
            queue,
            repository,
            build_limiter(registry.all()),
            registry,
            StaticFetcher(http_client),
            RobotsCache(http_client),
            concurrency=1,
        )
        for _ in range(2):
            job = await queue.get()
            await worker.process(job)
        assert await scheduler.seed_sites() == 0
