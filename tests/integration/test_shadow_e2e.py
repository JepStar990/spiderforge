"""JS-site end-to-end crawl + shadow-mode promotion on real Postgres."""

from __future__ import annotations

from sqlalchemy import select

from spiderforge.browser.fetcher import PlaywrightFetcher
from spiderforge.browser.pool import BrowserPool
from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob, SiteConfig
from spiderforge.extraction import ExtractionEngine, SelectorHealthTracker
from spiderforge.extraction.shadow import ShadowRunner
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage.models import RecordRow
from spiderforge.validation import ContractValidator, QuarantineGate

JS_SITE_YAML = """
slug: js-site
name: JS Site
version: 1
schema_version: 1
base_url: {base}
urls:
  - {base}/page/js
requires_js: true
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: css
        selector: "article h1"
  - name: author
    type: str
    required: true
    strategies:
      - kind: css
        selector: ".byline"
rate_limit:
  bucket: {rate: 100.0, burst: 50}
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
"""


def build_worker(repository, registry, http_client, pool: BrowserPool, min_shadow_batches: int = 3):
    limiter = build_limiter(registry.all())
    static = StaticFetcher(http_client)
    browser = PlaywrightFetcher(pool)
    health = SelectorHealthTracker(repository)
    engine = ExtractionEngine(health=health)
    validator = ContractValidator(repository)
    gate = QuarantineGate(repository)
    shadow = ShadowRunner(engine, repository, min_batches=min_shadow_batches)
    stage = ExtractValidateStoreStage(repository, engine, validator, gate, shadow)
    queue = MemoryQueue()
    robots = RobotsCache(http_client)
    worker = CrawlWorker(
        queue,
        repository,
        limiter,
        registry,
        static,
        robots,
        browser_fetcher=browser,
        content_stage=stage,
        concurrency=1,
    )
    return worker


def write_site(tmp_path, content: str) -> SiteRegistry:
    path = tmp_path / "js-site.yaml"
    path.write_text(content)
    return SiteRegistry(tmp_path)


class TestJsSiteEndToEnd:
    async def test_js_site_crawled_via_browser(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        pool = BrowserPool(budget=1)
        await pool.start()
        try:
            registry = write_site(
                tmp_path, JS_SITE_YAML.replace("{base}", fixture_server.base_url)
            )
            worker = build_worker(repository, registry, http_client, pool)
            url = f"{fixture_server.base_url}/page/js"

            await worker.process(CrawlJob(site_slug="js-site", url=url))

            async with repository._sessions() as session:
                rows = (await session.execute(select(RecordRow))).scalars().all()
                assert len(rows) == 1
                assert rows[0].payload["title"] == "Rendered by JavaScript"
                assert rows[0].payload["author"] == "JS Author"
        finally:
            await pool.stop()


class TestShadowPromotionE2E:
    async def test_version_bump_shadows_then_promotes(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        pool = BrowserPool(budget=1)
        await pool.start()
        try:
            # Active config v1: the ORIGINAL selector (article h1 works).
            active_v1 = SiteConfig.model_validate(
                {
                    "slug": "shadow-site",
                    "name": "Shadow",
                    "version": 1,
                    "base_url": fixture_server.base_url,
                    "urls": [f"{fixture_server.base_url}/page/mutable"],
                    "fields": [
                        {
                            "name": "title",
                            "type": "str",
                            "required": True,
                            "strategies": [{"kind": "css", "selector": "article h1"}],
                        }
                    ],
                }
            )
            await repository.set_active_config("shadow-site", active_v1)

            # The YAML proposes v2: same field via a different (still valid)
            # selector — the site "changed markup", operator bumped version.
            new_yaml = """
slug: shadow-site
name: Shadow
version: 2
schema_version: 1
base_url: {base}
urls:
  - {base}/page/mutable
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
""".replace("{base}", fixture_server.base_url)
            registry = write_site(tmp_path, new_yaml)
            worker = build_worker(repository, registry, http_client, pool, min_shadow_batches=3)
            url = f"{fixture_server.base_url}/page/mutable"

            # First crawl runs in shadow: storage still from v1.
            await worker.process(CrawlJob(site_slug="shadow-site", url=url))
            active = await repository.get_active_config("shadow-site")
            assert active is not None and active.version == 1

            # Two more shadow batches -> promotion threshold reached.
            # /page/mutable serves fresh content each fetch, so every crawl
            # runs the full content stage.
            for _ in range(2):
                await worker.process(CrawlJob(site_slug="shadow-site", url=url))

            active = await repository.get_active_config("shadow-site")
            assert active is not None
            assert active.version == 2  # auto-promoted after 3 clean batches
        finally:
            await pool.stop()

    async def test_losing_shadow_never_promotes(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        pool = BrowserPool(budget=1)
        await pool.start()
        try:
            active_v1 = SiteConfig.model_validate(
                {
                    "slug": "shadow-site",
                    "name": "Shadow",
                    "version": 1,
                    "base_url": fixture_server.base_url,
                    "urls": [f"{fixture_server.base_url}/page/mutable"],
                    "fields": [
                        {
                            "name": "title",
                            "type": "str",
                            "required": True,
                            "strategies": [{"kind": "css", "selector": "article h1"}],
                        }
                    ],
                }
            )
            await repository.set_active_config("shadow-site", active_v1)

            # v2 with a broken selector must NOT get promoted.
            bad_yaml = """
slug: shadow-site
name: Shadow
version: 2
schema_version: 1
base_url: {base}
urls:
  - {base}/page/mutable
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: css
        selector: ".class-that-does-not-exist"
rate_limit:
  bucket: {rate: 100.0, burst: 50}
retry:
  max_retries: 1
  base_delay_s: 0.01
  max_delay_s: 0.05
""".replace("{base}", fixture_server.base_url)
            registry = write_site(tmp_path, bad_yaml)
            worker = build_worker(repository, registry, http_client, pool, min_shadow_batches=2)
            url = f"{fixture_server.base_url}/page/mutable"

            for _ in range(2):
                await worker.process(CrawlJob(site_slug="shadow-site", url=url))

            active = await repository.get_active_config("shadow-site")
            assert active is not None
            assert active.version == 1  # the broken shadow never shipped
        finally:
            await pool.stop()
