"""End-to-end robots.txt enforcement through the worker."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.monitoring import metrics
from spiderforge.pipeline import CrawlWorker
from spiderforge.queue import MemoryQueue
from spiderforge.storage import PostgresRepository
from tests.integration.fixture_server import FixtureServer

SITE_YAML = """
slug: robots-site
name: Robots Site
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/page/hello
crawl_interval_seconds: 3600
respect_robots: {respect_robots}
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


def write_site_config(tmp_path: Path, base_url: str, respect_robots: bool = True) -> SiteRegistry:
    content = (
        SITE_YAML.replace("{base}", base_url)
        .replace("{respect_robots}", str(respect_robots).lower())
    )
    (tmp_path / "robots-site.yaml").write_text(content)
    return SiteRegistry(tmp_path)


def make_worker(
    registry: SiteRegistry,
    repository: PostgresRepository,
    http_client: httpx.AsyncClient,
) -> CrawlWorker:
    return CrawlWorker(
        MemoryQueue(),
        repository,
        build_limiter(registry.all()),
        registry,
        StaticFetcher(http_client),
        RobotsCache(http_client),
        concurrency=1,
    )


class TestRobotsEnforcement:
    async def test_disallowed_path_is_skipped_without_a_fetch(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        fixture_server.robots_body = "User-agent: *\nDisallow: /page/hello\n"
        registry = write_site_config(tmp_path, fixture_server.base_url)
        worker = make_worker(registry, repository, http_client)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug="robots-site", url=url))

        # No fetch happened (content_hash only set by the content stage),
        # but the URL is persisted on its normal schedule for later retries.
        state = await repository.get_state(url)
        assert state is not None
        assert state.content_hash is None
        assert state.next_due_at > datetime.now(UTC)
        assert metrics.ROBOTS_SKIPS.labels("robots-site")._value.get() == 1

    async def test_allowed_path_crawls_normally(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        # Empty robots_body -> 404 -> no rules.
        registry = write_site_config(tmp_path, fixture_server.base_url)
        worker = make_worker(registry, repository, http_client)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug="robots-site", url=url))

        state = await repository.get_state(url)
        assert state is not None
        assert state.content_hash and len(state.content_hash) == 64

    async def test_respect_robots_false_bypasses_disallow(
        self,
        fixture_server: FixtureServer,
        repository: PostgresRepository,
        http_client: httpx.AsyncClient,
        tmp_path: Path,
    ) -> None:
        fixture_server.robots_body = "User-agent: *\nDisallow: /\n"
        registry = write_site_config(tmp_path, fixture_server.base_url, respect_robots=False)
        worker = make_worker(registry, repository, http_client)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug="robots-site", url=url))

        state = await repository.get_state(url)
        assert state is not None
        assert state.content_hash and len(state.content_hash) == 64
