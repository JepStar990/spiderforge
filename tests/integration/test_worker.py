"""Full worker state machine against the fixture server + real Postgres."""

from __future__ import annotations

import asyncio

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import (
    CrawlJob,
    CrawlStateEnum,
    FetchRequest,
    FetchResult,
    SiteConfig,
)
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.monitoring import metrics
from spiderforge.pipeline import CrawlWorker
from spiderforge.queue import MemoryQueue


def site_config(base_url: str, **overrides: object) -> SiteConfig:
    base: dict[str, object] = {
        "slug": "fixture-site",
        "name": "Fixture Site",
        "base_url": base_url,
        "allowed_domains": ["127.0.0.1"],
        "crawl_interval_seconds": 3600,
        "urls": [f"{base_url}/page/hello"],
        "fields": [
            {
                "name": "title",
                "type": "str",
                "strategies": [{"kind": "css", "selector": "h1"}],
            }
        ],
        "rate_limit": {
            "bucket": {"rate": 100.0, "burst": 20},
            "aimd": {"initial_concurrency": 4, "max_concurrency": 8},
            "circuit_breaker": {
                "failure_threshold": 0.5,
                "min_samples": 4,
                "recovery_timeout_s": 0.3,
                "half_open_probes": 2,
            },
        },
        "retry": {"max_retries": 3, "base_delay_s": 0.01, "max_delay_s": 0.05},
    }
    base.update(overrides)
    return SiteConfig.model_validate(base)


def make_worker(registry: SiteRegistry, repository, http_client, queue: MemoryQueue):
    limiter = build_limiter(registry.all())
    fetcher = StaticFetcher(http_client)
    robots = RobotsCache(http_client)
    return CrawlWorker(
        queue, repository, limiter, registry, fetcher, robots, concurrency=1
    )


class _CrashOnPathFetcher:
    """Fetcher that raises an untyped error for one URL path and delegates
    everything else — stands in for a raw transport/driver failure that
    escapes the Retryable/PermanentFetchError typing."""

    def __init__(self, delegate: StaticFetcher, crash_path: str) -> None:
        self._delegate = delegate
        self._crash_path = crash_path

    async def fetch(self, request: FetchRequest) -> FetchResult:
        if self._crash_path in request.url:
            raise RuntimeError("simulated driver crash")
        return await self._delegate.fetch(request)


class TestWorkerIncremental:
    async def test_first_fetch_tracks_content_identity(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(fixture_server.base_url)
        registry = self._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)

        url = f"{fixture_server.base_url}/page/hello"
        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))

        state = await repository.get_state(url)
        assert state is not None
        assert state.content_hash and len(state.content_hash) == 64
        assert state.etag
        assert state.state == CrawlStateEnum.ACTIVE
        assert state.next_due_at is not None

    async def test_304_avoids_body_transfer(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(fixture_server.base_url)
        registry = self._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        first = await repository.get_state(url)
        assert first is not None

        before = metrics.HTTP_304_TOTAL.labels(cfg.slug)._value.get()
        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        after = metrics.HTTP_304_TOTAL.labels(cfg.slug)._value.get()
        assert (after - before) == 1.0

        state = await repository.get_state(url)
        assert state is not None
        assert state.content_hash == first.content_hash  # nothing changed

    async def test_unchanged_content_skips_parse(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        # /page/mutable serves no validators mid-change... use hash path:
        # fetch twice with identical content -> second run hits the hash skip.
        cfg = site_config(fixture_server.base_url)
        registry = self._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        url = f"{fixture_server.base_url}/page/hello"

        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        before = metrics.HASH_SKIP_TOTAL.labels(cfg.slug)._value.get()
        # Force a network fetch with the same content (no etag sent) by
        # clearing the stored validators.
        state = await repository.get_state(url)
        assert state is not None
        state.etag = None
        state.last_modified = None
        await repository.upsert_state(state)

        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        after = metrics.HASH_SKIP_TOTAL.labels(cfg.slug)._value.get()
        assert (after - before) == 1.0

    async def test_changed_content_updates_hash(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(fixture_server.base_url)
        registry = self._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        url = f"{fixture_server.base_url}/page/mutable"

        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        first = await repository.get_state(url)
        assert first is not None

        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        second = await repository.get_state(url)
        assert second is not None
        assert second.content_hash != first.content_hash  # detected the change

    @staticmethod
    def _registry(tmp_path, cfg: SiteConfig) -> SiteRegistry:
        path = tmp_path / f"{cfg.slug}.yaml"
        import yaml

        path.write_text(yaml.safe_dump(cfg.model_dump(mode="json")))
        return SiteRegistry(tmp_path)


class TestWorkerFailures:
    async def test_404_marks_url_dead(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(fixture_server.base_url)
        registry = TestWorkerIncremental._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        url = f"{fixture_server.base_url}/missing"

        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        state = await repository.get_state(url)
        assert state is not None
        assert state.state == CrawlStateEnum.DEAD

    async def test_transient_500_retries_then_succeeds(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(fixture_server.base_url)
        registry = TestWorkerIncremental._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        url = f"{fixture_server.base_url}/errors/transient"
        fixture_server.transient_failures_left = 2

        before = metrics.RETRIES_TOTAL.labels(cfg.slug)._value.get()
        job = CrawlJob(site_slug=cfg.slug, url=url)
        # Retryable failures defer instead of sleeping: two re-deliveries
        # (attempt counter on the job), then the fetch succeeds.
        for _ in range(3):
            await worker.process(job)
        after = metrics.RETRIES_TOTAL.labels(cfg.slug)._value.get()

        assert (after - before) == 2.0  # exactly two retries, then success
        state = await repository.get_state(url)
        assert state is not None
        assert state.state == CrawlStateEnum.ACTIVE
        assert state.content_hash  # content captured after recovery

    async def test_exhausted_retries_mark_error(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(
            fixture_server.base_url,
            retry={"max_retries": 1, "base_delay_s": 0.01, "max_delay_s": 0.05},
        )
        registry = TestWorkerIncremental._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        url = f"{fixture_server.base_url}/errors/sustained"

        job = CrawlJob(site_slug=cfg.slug, url=url)
        # max_retries=1: first delivery defers, second is exhausted.
        await worker.process(job)
        await worker.process(job)
        state = await repository.get_state(url)
        assert state is not None
        assert state.state == CrawlStateEnum.ERROR
        assert state.error_count == 1
        assert state.next_due_at is not None  # scheduled for a later retry

    async def test_breaker_opens_fails_fast_then_recovers(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(fixture_server.base_url)
        registry = TestWorkerIncremental._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        base = fixture_server.base_url

        # 4 sustained 503s trip the breaker (min_samples=4, threshold=0.5)
        for i in range(4):
            await worker.process(
                CrawlJob(site_slug=cfg.slug, url=f"{base}/errors/sustained#n{i}")
            )

        # Next job: breaker open -> fail fast, job re-queued with cooldown.
        await worker.process(CrawlJob(site_slug=cfg.slug, url=f"{base}/errors/sustained#n4"))
        await asyncio.sleep(0.4)  # recovery_timeout_s = 0.3
        assert await queue.size() >= 1  # job was nacked and came back

        # Site recovers; HALF_OPEN probe succeeds -> circuit closes.
        fixture_server.sustained_healthy = True
        job = await queue.get()
        assert job is not None
        await worker.process(job)
        state = await repository.get_state(job.url)
        assert state is not None
        assert state.state == CrawlStateEnum.ACTIVE
        assert state.content_hash

    async def test_raw_fetch_exception_does_not_leak_limiter_slot(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        # initial_concurrency=1: a single leaked slot would park every later
        # job for this domain on acquire forever (the #95 livelock).
        cfg = site_config(
            fixture_server.base_url,
            rate_limit={
                "bucket": {"rate": 100.0, "burst": 20},
                "aimd": {"initial_concurrency": 1, "max_concurrency": 1},
                "circuit_breaker": {
                    "failure_threshold": 0.5,
                    "min_samples": 4,
                    "recovery_timeout_s": 0.3,
                    "half_open_probes": 2,
                },
            },
        )
        registry = TestWorkerIncremental._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        worker._static = _CrashOnPathFetcher(worker._static, "/errors/")

        # First delivery crashes with an untyped error: process() nacks it.
        await worker.process(
            CrawlJob(site_slug=cfg.slug, url=f"{fixture_server.base_url}/errors/transient")
        )

        # The slot must have been returned: a second job for the same
        # domain completes instead of parking on acquire.
        url = f"{fixture_server.base_url}/page/hello"
        async with asyncio.timeout(2):
            await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        state = await repository.get_state(url)
        assert state is not None
        assert state.state == CrawlStateEnum.ACTIVE


class TestWorkerInfraRecovery:
    async def test_storage_outage_requeues_job(
        self, fixture_server, repository, http_client, tmp_path
    ) -> None:
        cfg = site_config(fixture_server.base_url)
        registry = TestWorkerIncremental._registry(tmp_path, cfg)
        queue = MemoryQueue()
        worker = make_worker(registry, repository, http_client, queue)
        worker._storage_backoff_s = 0.2
        url = f"{fixture_server.base_url}/page/hello"

        # Sabotage the repository: every call raises StorageError.
        from spiderforge.contracts.errors import StorageError

        original = repository.get_state

        async def broken(_: str):
            raise StorageError("simulated outage")

        repository.get_state = broken  # type: ignore[method-assign]
        await worker.process(CrawlJob(site_slug=cfg.slug, url=url))
        await asyncio.sleep(0.3)  # nack delay before requeue
        assert await queue.size() >= 1  # job survived the outage

        repository.get_state = original  # type: ignore[method-assign]
        await asyncio.sleep(0.3)  # nack delay
        job = await queue.get()
        assert job is not None
        await worker.process(job)
        state = await repository.get_state(url)
        assert state is not None
        assert state.state == CrawlStateEnum.ACTIVE
