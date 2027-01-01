"""The crawl worker — the per-URL state machine.

One job walks: fetch (one attempt per delivery; retryable failures are
re-queued with backoff instead of sleeping in the slot) -> 304/hash skip
-> content stage (extract/validate/store) -> terminal state. Every
transition is persisted, so a crash resumes exactly where it stopped,
and every outcome is logged + metered. Nothing fails silently.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from urllib.parse import urlparse

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.errors import (
    CircuitOpenError,
    PermanentFetchError,
    RetryableDefer,
    RetryableFetchError,
    StorageError,
)
from spiderforge.contracts.models import (
    CrawlJob,
    CrawlState,
    CrawlStateEnum,
    FetchRequest,
    FetchResult,
    FetchSource,
    SiteConfig,
)
from spiderforge.http.api_fetcher import ApiFetcher
from spiderforge.http.ratelimit import RateLimitCoordinationError
from spiderforge.http.retry import RetryPolicy
from spiderforge.http.robots import RobotsCache
from spiderforge.monitoring import logging as slog
from spiderforge.monitoring import metrics
from spiderforge.pipeline.discovery import LinkDiscovery
from spiderforge.pipeline.plugin_discovery import PluginDiscovery
from spiderforge.pipeline.scheduler import make_seed_due_at
from spiderforge.ports import Fetcher, QueueBackend, RateLimiter, StorageRepository

log = slog.get_logger("worker")

# Post-fetch content handling: Phase 2 persists raw state; Phase 3 swaps in
# extract -> validate -> store behind the same signature.
ContentStage = Callable[[FetchResult, SiteConfig, CrawlState], Awaitable[CrawlState]]


def pick_proxy(config: SiteConfig, cursor: int) -> tuple[str | None, int]:
    """Round-robin per-site proxy selection: (proxy_url, next_cursor).

    Returns (None, cursor) when the site has no proxy config — direct
    connections remain the default.
    """
    if config.proxy is None:
        return None, cursor
    urls = config.proxy.urls
    return urls[cursor % len(urls)], cursor + 1


def synthetic_document_result(job: CrawlJob) -> FetchResult:
    """FetchResult for a feed-extract job: the entry JSON IS the document.

    sort_keys=True keeps the body bytes (and thus content_hash)
    deterministic regardless of dict ordering — the same sha256-of-body
    convention the fetchers use.
    """
    assert job.document_meta is not None
    body = json.dumps(job.document_meta, sort_keys=True).encode()
    return FetchResult(
        url=job.url,
        status_code=200,
        headers={"content-type": "application/json"},
        body=body,
        content_hash=hashlib.sha256(body).hexdigest(),
        fetched_at=datetime.now(UTC),
        fetch_ms=0.0,
        source=FetchSource.NETWORK,
    )


class CrawlWorker:
    def __init__(
        self,
        queue: QueueBackend,
        storage: StorageRepository,
        limiter: RateLimiter,
        registry: SiteRegistry,
        static_fetcher: Fetcher,
        robots: RobotsCache,
        browser_fetcher: Fetcher | None = None,
        content_stage: ContentStage | None = None,
        discovery: LinkDiscovery | None = None,
        plugin_discovery: PluginDiscovery | None = None,
        concurrency: int = 4,
        storage_backoff_s: float = 5.0,
    ) -> None:
        self._queue = queue
        self._storage = storage
        self._limiter = limiter
        self._registry = registry
        self._static = static_fetcher
        self._robots = robots
        self._browser = browser_fetcher
        self._content_stage = content_stage or self._persist_content_stage
        self._discovery = discovery
        self._plugin_discovery = plugin_discovery
        self._proxy_cursors: dict[str, int] = {}
        self._api_fetchers: dict[str, ApiFetcher] = {}
        self._concurrency = concurrency
        self._storage_backoff_s = storage_backoff_s

    # ------------------------------------------------------------ public API

    async def run(self) -> None:
        """Run N concurrent job loops until cancelled."""
        loops = [self._loop() for _ in range(self._concurrency)]
        await asyncio.gather(*loops)

    async def process(self, job: CrawlJob) -> None:
        """Process one job to a terminal state. Never raises (logs + nack)."""
        slog.bind_job(job.site_slug, job.url)
        try:
            try:
                await self._process(job)
                await self._queue.ack(job)
            except CircuitOpenError:
                # Fail fast: the target is protected; try again later.
                cooldown = await self._breaker_cooldown(job.site_slug)
                await self._queue.nack(job, delay_s=cooldown)
            except RateLimitCoordinationError:
                # Fail-closed distributed limiting (issue #79): shared budget
                # state is unreachable — defer, never fetch ungoverned.
                metrics.COORDINATION_FAILURES.inc()
                log.error("rate_limit_coordination_failed", site=job.site_slug)
                await self._queue.nack(job, delay_s=5.0)
            except RetryableDefer as exc:
                # Politeness without occupying the slot: the queue
                # re-delivers after the backoff.
                job.attempts += 1
                await self._queue.nack(job, delay_s=exc.delay_s)
            except StorageError:
                log.warning("storage_unavailable", delay_s=self._storage_backoff_s)
                await self._queue.nack(job, delay_s=self._storage_backoff_s)
            except Exception:
                log.exception("job_crashed")
                await self._queue.nack(job, delay_s=10.0)
        finally:
            slog.clear_job()

    # ------------------------------------------------------------ state machine

    async def _process(self, job: CrawlJob) -> None:
        config = self._registry.get(job.site_slug)
        state = await self._storage.get_state(job.url) or CrawlState(
            url=job.url, site_slug=job.site_slug
        )

        if job.document_meta is not None:
            # Feed-extract: entry metadata is the whole document — no
            # HTTP fetch, no robots gate, no rate limiter, no retries
            # (nothing to retry).
            result = synthetic_document_result(job)
            if await self._skip_if_unchanged(config, state, result):
                return
            await self._content_stage(result, config, state)
            return  # no link/plugin discovery on synthetic documents

        # One proxy per job (round-robin across the site's proxy list);
        # robots.txt goes through the same transport as the fetch itself.
        proxy, cursor = pick_proxy(config, self._proxy_cursors.get(job.site_slug, 0))
        self._proxy_cursors[job.site_slug] = cursor

        if config.respect_robots and not await self._robots.allowed(
            job.url, user_agent=config.user_agent, proxy=proxy
        ):
            await self._skip_disallowed(config, state)
            return

        domain = urlparse(job.url).hostname or "unknown"
        policy = RetryPolicy(config.retry)
        fetcher = self._pick_fetcher(config)

        # One fetch attempt per delivery. A retryable failure re-queues the
        # job with backoff (#51): the slot serves the next job immediately
        # and the attempt counter on the job keeps retries bounded.
        attempt = job.attempts
        await self._limiter.acquire(domain)
        t0 = time.monotonic()
        released = False
        try:
            result = await fetcher.fetch(self._request(job, config, state, proxy=proxy))
            latency_ms = (time.monotonic() - t0) * 1000.0
            await self._limiter.release(domain, True, result.status_code, latency_ms)
            released = True
            self._observe_fetch(config.slug, result.status_code, latency_ms)
        except RetryableFetchError as exc:
            latency_ms = (time.monotonic() - t0) * 1000.0
            await self._limiter.release(domain, False, exc.status_code, latency_ms)
            released = True
            self._observe_fetch(config.slug, exc.status_code, latency_ms)
            if attempt >= config.retry.max_retries:
                metrics.FETCH_ERRORS.labels(config.slug, "retryable_exhausted").inc()
                await self._mark_error(state, config, f"retries exhausted: {exc}")
                return
            delay = policy.delay_for(attempt, exc.retry_after)
            metrics.RETRIES_TOTAL.labels(config.slug).inc()
            log.warning("fetch_retryable", attempt=attempt, delay_s=round(delay, 2))
            raise RetryableDefer(delay) from exc
        except PermanentFetchError as exc:
            latency_ms = (time.monotonic() - t0) * 1000.0
            # Target responded: this is URL-level failure, not target breakage.
            await self._limiter.release(domain, True, exc.status_code, latency_ms)
            released = True
            self._observe_fetch(config.slug, exc.status_code, latency_ms)
            if exc.status_code in (404, 403):
                await self._mark_dead(state, config, str(exc))
            else:
                await self._mark_error(state, config, str(exc))
            return
        except BaseException:
            # Untyped failure: raw transport/driver errors and mid-fetch
            # cancellation (arq's job timeout cancels the task, and
            # CancelledError is not an Exception). The slot was acquired
            # above — return it exactly once or it leaks forever and every
            # later job for this domain parks on acquire forever (#95).
            if not released:
                latency_ms = (time.monotonic() - t0) * 1000.0
                await self._limiter.release(domain, False, None, latency_ms)
            raise

        # Incremental crawl: 304 -> nothing changed; hash-equal -> skip parse.
        if result.source == FetchSource.NOT_MODIFIED:
            metrics.HTTP_304_TOTAL.labels(config.slug).inc()
            state.updated_at = datetime.now(UTC)
            state.next_due_at = make_seed_due_at(config.crawl_interval_seconds)
            await self._storage.upsert_state(state)
            return

        if await self._skip_if_unchanged(config, state, result):
            return

        # Content changed (or first fetch): hand to the content stage.
        await self._content_stage(result, config, state)

        # Optional link discovery: follow unseen links found on the page.
        # New jobs inherit the site's rate limit when they are fetched.
        if self._discovery is not None:
            await self._discovery.discover(result, config)

        # Optional plugin discovery: the site's parser plugin may add
        # frontier URLs of its own (same guardrails, same rate limit).
        if self._plugin_discovery is not None:
            await self._plugin_discovery.discover(result, config)

    # ------------------------------------------------------------ stages

    async def _persist_content_stage(
        self, result: FetchResult, config: SiteConfig, state: CrawlState
    ) -> CrawlState:
        """Phase 2 stage: track content identity, parse arrives in Phase 3."""
        state.content_hash = result.content_hash
        state.etag = result.etag
        state.last_modified = result.last_modified
        state.updated_at = datetime.now(UTC)
        state.next_due_at = make_seed_due_at(config.crawl_interval_seconds)
        state.state = CrawlStateEnum.ACTIVE
        await self._storage.upsert_state(state)
        log.info("content_tracked", hash=result.content_hash)
        return state

    # ------------------------------------------------------------ helpers

    def _pick_fetcher(self, config: SiteConfig) -> Fetcher:
        if config.api is not None:
            # One ApiFetcher per site — it holds the site's endpoint
            # template and app-style headers, nothing stateful.
            fetcher = self._api_fetchers.get(config.slug)
            if fetcher is None:
                fetcher = ApiFetcher(config.api)
                self._api_fetchers[config.slug] = fetcher
            return fetcher
        if config.requires_js:
            if self._browser is None:
                raise RuntimeError(f"site {config.slug} requires_js but no browser fetcher")
            return self._browser
        return self._static

    @staticmethod
    def _request(
        job: CrawlJob,
        config: SiteConfig,
        state: CrawlState,
        *,
        proxy: str | None,
    ) -> FetchRequest:
        auth = config.auth
        return FetchRequest(
            url=job.url,
            site_slug=job.site_slug,
            etag=state.etag,
            last_modified=state.last_modified,
            timeout_s=config.request_timeout_s,
            requires_js=config.requires_js,
            headers=config.headers,
            cookies=list(auth.cookies) if auth else [],
            login=auth.login if auth else None,
            page_actions=list(config.page_actions),
            proxy=proxy,
        )

    @staticmethod
    def _observe_fetch(site: str, status: int | None, latency_ms: float) -> None:
        metrics.HTTP_REQUESTS.labels(site=site, status=str(status or "error")).inc()
        metrics.FETCH_DURATION.labels(site=site).observe(latency_ms / 1000.0)

    async def _skip_if_unchanged(
        self, config: SiteConfig, state: CrawlState, result: FetchResult
    ) -> bool:
        """Hash-equal content: touch the state and skip the content stage.

        Shared by the HTML/API fetch path and the feed-extract path — an
        unchanged feed entry must not re-extract on every refresh.
        """
        if result.content_hash != state.content_hash or state.content_hash is None:
            return False
        metrics.HASH_SKIP_TOTAL.labels(config.slug).inc()
        state.updated_at = datetime.now(UTC)
        state.next_due_at = make_seed_due_at(config.crawl_interval_seconds)
        await self._storage.upsert_state(state)
        return True

    async def _skip_disallowed(self, config: SiteConfig, state: CrawlState) -> None:
        """robots.txt says no: log + meter the skip and keep the URL scheduled.

        Persisting a state row (discover jobs have none yet) keeps the URL on
        its normal crawl interval instead of re-seeding it every scheduler
        tick; robots.txt may change, so the path stays retriable.
        """
        metrics.ROBOTS_SKIPS.labels(config.slug).inc()
        log.info("robots_skip", url=state.url)
        state.state = CrawlStateEnum.ACTIVE
        state.updated_at = datetime.now(UTC)
        state.next_due_at = make_seed_due_at(config.crawl_interval_seconds)
        await self._storage.upsert_state(state)

    async def _mark_dead(self, state: CrawlState, config: SiteConfig, reason: str) -> None:
        state.state = CrawlStateEnum.DEAD
        state.last_error = reason
        state.updated_at = datetime.now(UTC)
        metrics.URL_STATES.labels(config.slug, "dead").inc()
        await self._storage.upsert_state(state)
        log.info("url_dead", reason=reason)

    async def _mark_error(self, state: CrawlState, config: SiteConfig, reason: str) -> None:
        state.state = CrawlStateEnum.ERROR
        state.error_count += 1
        state.last_error = reason
        state.updated_at = datetime.now(UTC)
        state.next_due_at = make_seed_due_at(config.crawl_interval_seconds)
        metrics.URL_STATES.labels(config.slug, "error").inc()
        await self._storage.upsert_state(state)
        log.error("url_error", reason=reason, error_count=state.error_count)

    async def _breaker_cooldown(self, site_slug: str) -> float:
        try:
            return self._registry.get(site_slug).rate_limit.circuit_breaker.recovery_timeout_s
        except Exception:
            return 60.0

    # ------------------------------------------------------------ loop

    async def _loop(self) -> None:
        while True:
            job = await self._queue.get()
            if job is None:
                await asyncio.sleep(0.1)
                continue
            await self.process(job)
