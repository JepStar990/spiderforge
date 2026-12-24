"""Spiderforge CLI entry point.

Subcommands map to the product's operational verbs. Phase-gated commands
raise a clear "not implemented in this phase" error rather than failing
silently.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Protocol

import httpx
from redis.asyncio import Redis
from sqlalchemy.ext.asyncio import AsyncEngine

from spiderforge.config import Settings, lint_site_config, load_all_sites, load_site_config
from spiderforge.contracts.errors import ConfigError, SpiderforgeError
from spiderforge.contracts.models import SiteConfig

if TYPE_CHECKING:
    from spiderforge.browser.pool import BrowserPool
    from spiderforge.config.registry import SiteRegistry
    from spiderforge.pipeline.worker import CrawlWorker
    from spiderforge.queue.arq_backend import ArqQueue
    from spiderforge.queue.memory import MemoryQueue
    from spiderforge.storage.repository import SqlRepository


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


@dataclass
class Stack:
    """The fully wired component graph, shared by the CLI entrypoints."""

    settings: Settings
    registry: SiteRegistry
    engine: AsyncEngine
    storage: SqlRepository
    queue: MemoryQueue | ArqQueue
    redis: Redis[bytes] | None
    client: httpx.AsyncClient
    proxy_clients: dict[str, httpx.AsyncClient]
    worker: CrawlWorker
    browser_pool: BrowserPool | None


def _report_lint_issues(label: str, config: SiteConfig) -> int:
    """Print every semantic lint finding for one config; return the count."""
    issues = lint_site_config(config)
    for issue in issues:
        print(
            f"FAIL {label}: field {issue.field!r} strategy {issue.strategy_index}: "
            f"transform {issue.transform.value!r} on type {issue.field_type.value!r}: "
            f"{issue.problem}",
            file=sys.stderr,
        )
    return len(issues)


def cmd_validate_config(args: argparse.Namespace) -> None:
    if args.config:
        path = Path(args.config)
        config = load_site_config(path)
        count = _report_lint_issues(path.name, config)
        if count:
            _fail(f"{path.name}: {count} semantic lint issue(s)")
        print(f"OK   {path.name}: site {config.slug!r} v{config.version} "
              f"({len(config.fields)} fields, js={config.requires_js})")
        return

    settings = Settings(config_dir=args.config_dir) if args.config_dir else Settings()
    sites = load_all_sites(settings.resolved_config_dir)
    if not sites:
        _fail(f"no site configs found in {settings.resolved_config_dir}")
    total = 0
    for slug, config in sites.items():
        count = _report_lint_issues(slug, config)
        total += count
        if count:
            continue
        print(f"OK   {slug:<24} v{config.version}  {len(config.fields)} fields "
              f"{len(config.urls)} urls  js={config.requires_js}")
    if total:
        _fail(f"{total} semantic lint issue(s) across site configs")


class _CrawlStateResetter(Protocol):
    """The storage surface reset-crawl needs (keeps the flow testable)."""

    async def count_crawl_state(self, site_slug: str) -> int: ...
    async def clear_crawl_state(self, site_slug: str) -> int: ...


async def _reset_crawl(
    storage: _CrawlStateResetter,
    site_slug: str,
    *,
    assume_yes: bool,
) -> None:
    """Clear one site's crawl state after a confirmation prompt."""
    count = await storage.count_crawl_state(site_slug)
    if count == 0:
        print(f"reset-crawl: no crawl state for site {site_slug!r}; nothing to do")
        return
    if not assume_yes:
        answer = await asyncio.to_thread(
            input,
            f"clear crawl state for site {site_slug!r} ({count} URL(s)) "
            "and force a full re-crawl? [y/N] ",
        )
        if answer.strip().lower() not in ("y", "yes"):
            print("reset-crawl: aborted")
            return
    cleared = await storage.clear_crawl_state(site_slug)
    print(
        f"reset-crawl: cleared {cleared} crawl state row(s) for site {site_slug!r}; "
        "the next scheduler tick seeds a full re-crawl"
    )


def cmd_reset_crawl(args: argparse.Namespace) -> None:
    """CLI entrypoint: clear crawl_state for a site to force a full re-crawl."""
    from spiderforge.config.registry import SiteRegistry
    from spiderforge.storage import build_repository
    from spiderforge.storage.db import build_engine, build_session_factory

    settings = Settings(config_dir=args.config_dir) if args.config_dir else Settings()
    registry = SiteRegistry(settings.resolved_config_dir)
    if args.site not in registry.all():
        _fail(f"unknown site slug {args.site!r}: not in {settings.resolved_config_dir}")
    engine = build_engine(settings.database_url)
    if engine.dialect.name == "sqlite":
        from spiderforge.storage.db import ensure_schema

        ensure_schema(engine)
    storage = build_repository(build_session_factory(engine))

    async def run() -> None:
        try:
            await _reset_crawl(storage, args.site, assume_yes=args.yes)
        finally:
            await engine.dispose()

    asyncio.run(run())


def build_stack(settings: Settings) -> Stack:
    """Wire all components. Returns every part the entrypoints need."""
    from spiderforge.browser.fetcher import PlaywrightFetcher
    from spiderforge.browser.pool import BrowserPool
    from spiderforge.config import SiteRegistry
    from spiderforge.extraction import ExtractionEngine, PluginRegistry, SelectorHealthTracker
    from spiderforge.extraction.shadow import ShadowRunner
    from spiderforge.http.client import build_client
    from spiderforge.http.fetcher import StaticFetcher
    from spiderforge.http.ratelimit import build_limiter
    from spiderforge.http.robots import RobotsCache
    from spiderforge.pipeline import CrawlWorker
    from spiderforge.pipeline.discovery import LinkDiscovery
    from spiderforge.pipeline.plugin_discovery import PluginDiscovery
    from spiderforge.pipeline.stages import ExtractValidateStoreStage
    from spiderforge.ports import Fetcher
    from spiderforge.queue.memory import MemoryQueue
    from spiderforge.storage import build_repository
    from spiderforge.storage.db import build_engine, build_session_factory
    from spiderforge.validation import ContractValidator, QuarantineGate

    registry = SiteRegistry(settings.resolved_config_dir)
    engine = build_engine(settings.database_url)
    if engine.dialect.name == "sqlite":
        # SQLite has no migrations: the schema is created on startup.
        from spiderforge.storage.db import ensure_schema

        ensure_schema(engine)
    sessions = build_session_factory(engine)
    storage = build_repository(sessions)

    redis: Redis[bytes] | None = None
    if settings.queue_backend == "arq":
        from spiderforge.queue.arq_backend import ArqQueue

        redis = Redis.from_url(settings.redis_url)
        queue: MemoryQueue | ArqQueue = ArqQueue(
            settings.redis_url, expire_days=settings.job_expire_days
        )
    else:
        queue = MemoryQueue()

    limiter = build_limiter(registry.all(), redis=redis)
    client = build_client(timeout_s=30.0)
    # One client per distinct proxy URL (httpx proxies are per-client);
    # sites sharing a proxy share the client. Empty when no site uses one.
    proxy_clients = {
        url: build_client(proxy=url, timeout_s=30.0)
        for url in sorted(
            {url for site in registry.all().values() if site.proxy for url in site.proxy.urls}
        )
    }
    static_fetcher = StaticFetcher(client, proxy_clients=proxy_clients)
    robots = RobotsCache(client, proxy_clients=proxy_clients)

    health = SelectorHealthTracker(storage)
    plugins = PluginRegistry()  # shared: field extraction + plugin discovery
    extractor = ExtractionEngine(health=health, plugins=plugins)
    validator = ContractValidator(storage)
    gate = QuarantineGate(storage)
    shadow = ShadowRunner(extractor, storage)
    stage = ExtractValidateStoreStage(storage, extractor, validator, gate, shadow)

    # Browser gating (issue #79): a browserless worker gets NO pool and NO
    # browser fetcher — it also registers only the static arq queue, so
    # requires_js jobs structurally never reach it.
    if settings.browser_enabled:
        browser_pool = BrowserPool(budget=settings.browser_budget_total)
        browser_fetcher: Fetcher | None = PlaywrightFetcher(browser_pool)
    else:
        browser_pool = None
        browser_fetcher = None

    discovery = LinkDiscovery(storage, queue)
    plugin_discovery = PluginDiscovery(plugins, storage, queue)
    worker = CrawlWorker(
        queue,
        storage,
        limiter,
        registry,
        static_fetcher,
        robots,
        browser_fetcher=browser_fetcher,
        content_stage=stage,
        discovery=discovery,
        plugin_discovery=plugin_discovery,
        concurrency=settings.worker_concurrency,
    )
    return Stack(
        settings=settings,
        registry=registry,
        engine=engine,
        storage=storage,
        queue=queue,
        redis=redis,
        client=client,
        proxy_clients=proxy_clients,
        worker=worker,
        browser_pool=browser_pool,
    )


def _deployed_sha() -> str:
    """The git sha this checkout is running — deployment-consistency proof."""
    import subprocess

    repo_root = Path(__file__).resolve().parent.parent.parent
    try:
        return subprocess.run(
            ["git", "rev-parse", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def cmd_run_worker(args: argparse.Namespace) -> None:
    del args
    import asyncio
    import socket

    from spiderforge.monitoring import metrics
    from spiderforge.monitoring.logging import bind_worker, setup_logging
    from spiderforge.monitoring.server import start_metrics_server
    from spiderforge.pipeline import Scheduler
    from spiderforge.pipeline.api_discovery import ApiDiscovery
    from spiderforge.pipeline.feeds import FeedIngestion
    from spiderforge.pipeline.gdelt import GdeltDiscovery
    from spiderforge.pipeline.sitemaps import SitemapIngestion

    settings = Settings()
    setup_logging(settings.log_level)

    sha = _deployed_sha()
    worker_name = settings.worker_name or socket.gethostname()
    bind_worker(worker_name)
    metrics.BUILD_INFO.info({"sha": sha, "worker": worker_name})

    if settings.expected_sha and sha != settings.expected_sha:
        _fail(
            f"deployment version mismatch: running {sha[:12]}, "
            f"expected {settings.expected_sha[:12]} — deploy the pinned commit "
            "before starting this worker (issue #79)"
        )

    if settings.otel_enabled:
        from spiderforge.monitoring.tracing import setup_tracing

        setup_tracing(settings.otel_exporter_endpoint)

    stack = build_stack(settings)
    scheduler = Scheduler(
        stack.registry,
        stack.queue,
        stack.storage,
        interval_s=settings.scheduler_interval_s,
        sitemaps=SitemapIngestion(stack.client, stack.storage, stack.queue),
        raw_retention_days=settings.raw_retention_days,
        raw_retention_batch_size=settings.raw_retention_batch_size,
        api_discovery=ApiDiscovery(stack.storage, stack.queue),
        feeds=FeedIngestion(stack.client, stack.storage, stack.queue),
        gdelt=GdeltDiscovery(stack.storage, stack.queue, client=stack.client),
    )

    async def main_async() -> None:
        metrics_runner = await start_metrics_server(
            settings.metrics_port, host=settings.metrics_host
        )
        if stack.browser_pool is not None:
            await stack.browser_pool.start()
        print(
            f"spiderforge worker: name={worker_name}, sha={sha[:12]}, "
            f"backend={settings.queue_backend}, "
            f"scheduler={'on' if settings.scheduler_enabled else 'off'}, "
            f"browser={'on' if settings.browser_enabled else 'off'}, "
            f"metrics={settings.metrics_host}:{settings.metrics_port}, "
            f"concurrency={settings.worker_concurrency}"
        )
        try:
            if settings.queue_backend == "arq":
                # Distributed mode: the arq worker owns job delivery. The
                # scheduler may run alongside (default) or be suppressed
                # (worker-only machines — issue #79: exactly one scheduler).
                from spiderforge.queue.arq_backend import (
                    BROWSER_QUEUE_NAME,
                    build_arq_worker,
                    make_crawl_function,
                )

                crawl_fn = make_crawl_function(stack.worker.process)
                workers = [
                    build_arq_worker(
                        settings.redis_url,
                        crawl_fn,
                        concurrency=settings.worker_concurrency,
                    )
                ]
                if settings.browser_enabled:
                    workers.append(
                        build_arq_worker(
                            settings.redis_url,
                            crawl_fn,
                            concurrency=settings.worker_concurrency,
                            queue_name=BROWSER_QUEUE_NAME,
                        )
                    )
                coros = [w.async_run() for w in workers]
                if settings.scheduler_enabled:
                    coros.append(scheduler.run())
                await asyncio.gather(*coros)
            else:
                if settings.scheduler_enabled:
                    await asyncio.gather(stack.worker.run(), scheduler.run())
                else:
                    await stack.worker.run()
        finally:
            if stack.browser_pool is not None:
                await stack.browser_pool.stop()
            await metrics_runner.cleanup()
            for proxy_client in stack.proxy_clients.values():
                await proxy_client.aclose()
            await stack.client.aclose()
            await stack.engine.dispose()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main_async())


def cmd_run_scheduler(args: argparse.Namespace) -> None:
    """Scheduler-only process (distributed deployments)."""
    del args
    import asyncio

    from spiderforge.monitoring.logging import setup_logging
    from spiderforge.monitoring.server import start_metrics_server
    from spiderforge.pipeline import Scheduler
    from spiderforge.pipeline.api_discovery import ApiDiscovery
    from spiderforge.pipeline.feeds import FeedIngestion
    from spiderforge.pipeline.gdelt import GdeltDiscovery
    from spiderforge.pipeline.sitemaps import SitemapIngestion

    settings = Settings()
    setup_logging(settings.log_level)
    stack = build_stack(settings)

    scheduler = Scheduler(
        stack.registry,
        stack.queue,
        stack.storage,
        interval_s=settings.scheduler_interval_s,
        sitemaps=SitemapIngestion(stack.client, stack.storage, stack.queue),
        raw_retention_days=settings.raw_retention_days,
        raw_retention_batch_size=settings.raw_retention_batch_size,
        api_discovery=ApiDiscovery(stack.storage, stack.queue),
        feeds=FeedIngestion(stack.client, stack.storage, stack.queue),
        gdelt=GdeltDiscovery(stack.storage, stack.queue, client=stack.client),
    )

    async def main_async() -> None:
        # The queue-age gauge is computed here every tick; serve it on a
        # dedicated port so the worker's metrics_port stays untouched
        # (issue #91).
        metrics_runner = await start_metrics_server(
            settings.scheduler_metrics_port, host=settings.metrics_host
        )
        print(
            f"spiderforge scheduler: running, sha={_deployed_sha()[:12]}, "
            f"metrics={settings.metrics_host}:{settings.scheduler_metrics_port}"
        )
        try:
            await scheduler.run()
        finally:
            await metrics_runner.cleanup()

    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(main_async())


def cmd_migrate(args: argparse.Namespace) -> None:
    del args
    from pathlib import Path

    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    settings = Settings()
    if settings.database_url.startswith("sqlite"):
        # SQLite has no migration history: the schema is created fresh.
        from spiderforge.storage.db import build_engine, ensure_schema

        engine = build_engine(settings.database_url)
        ensure_schema(engine)
        print("sqlite backend: schema ensured (no migrations)")
        return
    ini_path = Path(__file__).resolve().parent.parent.parent / "alembic.ini"
    cfg = AlembicConfig(str(ini_path))
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    alembic_command.upgrade(cfg, "head")
    print("migrations applied")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spiderforge")
    parser.add_argument("--config-dir", help="site configs directory (default: configs/sites)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate-config", help="strictly validate site configs")
    p.add_argument("--config", help="validate a single site YAML file")
    p.set_defaults(func=cmd_validate_config)

    p = sub.add_parser(
        "reset-crawl", help="clear crawl state for a site (forces a full re-crawl)"
    )
    p.add_argument("--site", required=True, help="site slug to reset")
    p.add_argument("--yes", action="store_true", help="skip the confirmation prompt")
    p.set_defaults(func=cmd_reset_crawl)

    sub.add_parser("run-worker", help="run the crawl worker").set_defaults(func=cmd_run_worker)
    sub.add_parser(
        "run-scheduler", help="run only the scheduler (distributed deployments)"
    ).set_defaults(func=cmd_run_scheduler)
    sub.add_parser("migrate", help="apply database migrations").set_defaults(func=cmd_migrate)
    return parser


def cli() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except ConfigError as exc:
        _fail(str(exc))
    except SpiderforgeError as exc:
        _fail(str(exc))


if __name__ == "__main__":
    cli()
