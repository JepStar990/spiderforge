"""End-to-end: fetch -> extract -> validate -> store/quarantine on Postgres.

This is the litmus-test (a) machinery: a site declared purely in config
crawls end to end and produces validated rows — zero core-code changes.
"""

from __future__ import annotations

from sqlalchemy import select

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.extraction import ExtractionEngine, SelectorHealthTracker
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage.models import QuarantineRow, RecordRow, SelectorHealthRow
from spiderforge.validation import ContractValidator, QuarantineGate

SITE_YAML = """
slug: fixture-blog
name: Fixture Blog
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/page/hello
crawl_interval_seconds: 3600
fields:
  - name: title
    type: str
    required: true
    is_business_key: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Article'].headline | [0]"
      - kind: css
        selector: "article h1"
  - name: published_at
    type: datetime
    required: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Article'].datePublished | [0]"
      - kind: attribute
        selector: "time"
        attribute: "datetime"
  - name: author
    type: str
    required: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Article'].author | [0]"
      - kind: css
        selector: ".byline"
rate_limit:
  bucket: {rate: 100.0, burst: 50}
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
"""


def build_stack(repository, registry, http_client):
    limiter = build_limiter(registry.all())
    fetcher = StaticFetcher(http_client)
    health = SelectorHealthTracker(repository)
    engine = ExtractionEngine(health=health)
    validator = ContractValidator(repository)
    gate = QuarantineGate(repository)
    stage = ExtractValidateStoreStage(repository, engine, validator, gate)
    queue = MemoryQueue()
    robots = RobotsCache(http_client)
    worker = CrawlWorker(
        queue,
        repository,
        limiter,
        registry,
        fetcher,
        robots,
        content_stage=stage,
        concurrency=1,
    )
    return worker, queue


def write_site_config(tmp_path, base_url: str) -> SiteRegistry:
    path = tmp_path / "fixture-blog.yaml"
    path.write_text(SITE_YAML.replace("{base}", base_url))
    return SiteRegistry(tmp_path)


class TestEndToEnd:
    async def test_crawl_produces_validated_records(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        registry = write_site_config(tmp_path, fixture_server.base_url)
        worker, _ = build_stack(repository, registry, http_client)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug="fixture-blog", url=url))

        async with repository._sessions() as session:
            rows = (await session.execute(select(RecordRow))).scalars().all()
            assert len(rows) == 1
            row = rows[0]
            assert row.payload["title"] == "Hello World"
            assert row.payload["author"] == "Ada Lovelace"
            assert row.payload["published_at"] == "2026-01-15T00:00:00+00:00"
            assert row.field_sources["title"].startswith("jsonld:")

        state = await repository.get_state(url)
        assert state is not None
        assert state.state.value == "active"
        assert state.content_hash

    async def test_selector_health_is_persisted(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        registry = write_site_config(tmp_path, fixture_server.base_url)
        worker, _ = build_stack(repository, registry, http_client)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug="fixture-blog", url=url))

        async with repository._sessions() as session:
            rows = (await session.execute(select(SelectorHealthRow))).scalars().all()
            by_field = {(r.field, r.strategy_index): r for r in rows}
            # jsonld primary succeeded for every field
            assert all(by_field[(f, 0)].successes >= 1 for f in
                       ("title", "published_at", "author"))
            assert all(by_field[(f, 0)].consecutive_failures == 0 for f in
                       ("title", "published_at", "author"))

    async def test_broken_page_quarantines_instead_of_storing(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        registry = write_site_config(tmp_path, fixture_server.base_url)
        worker, _ = build_stack(repository, registry, http_client)
        url = f"{fixture_server.base_url}/page/broken"

        await worker.process(CrawlJob(site_slug="fixture-blog", url=url))

        async with repository._sessions() as session:
            records = (await session.execute(select(RecordRow))).scalars().all()
            quarantined = (
                await session.execute(select(QuarantineRow))
            ).scalars().all()
            assert len(records) == 0  # bad data never reached storage
            assert len(quarantined) == 1  # ...it is quarantined and auditable
            assert "title" in quarantined[0].issues["missing_fields"]

    async def test_duplicate_content_not_reinserted(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        registry = write_site_config(tmp_path, fixture_server.base_url)
        worker, _ = build_stack(repository, registry, http_client)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug="fixture-blog", url=url))
        # Force a full refetch of unchanged content (no validators sent).
        state = await repository.get_state(url)
        state.etag = None
        state.last_modified = None
        await repository.upsert_state(state)
        await worker.process(CrawlJob(site_slug="fixture-blog", url=url))

        async with repository._sessions() as session:
            rows = (await session.execute(select(RecordRow))).scalars().all()
            assert len(rows) == 1  # record_hash unique index deduped

    async def test_new_site_needs_no_core_changes(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        """Litmus (a): one new YAML + worker = validated rows in Postgres."""
        # A brand-new site config that has never existed before.
        new_yaml = SITE_YAML.replace("{base}", fixture_server.base_url).replace(
            "slug: fixture-blog", "slug: brand-new-site"
        ).replace("name: Fixture Blog", "name: Brand New Site")
        path = tmp_path / "brand-new-site.yaml"
        path.write_text(new_yaml)

        registry = SiteRegistry(tmp_path)
        worker, _ = build_stack(repository, registry, http_client)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug="brand-new-site", url=url))

        async with repository._sessions() as session:
            rows = (await session.execute(select(RecordRow))).scalars().all()
            assert len(rows) == 1
            assert rows[0].site_slug == "brand-new-site"
            assert rows[0].payload["title"] == "Hello World"
