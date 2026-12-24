"""Application settings — environment-driven via pydantic-settings.

Every knob that differs between environments (dev box, test, production)
lives here, never in code. Prefix: SPIDERFORGE_.
"""

from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="SPIDERFORGE_",
        env_file=".env",
        extra="ignore",
    )

    debug: bool = False
    log_level: str = "INFO"

    config_dir: Path = Path("configs/sites")

    # Queue backend: "memory" (default, single in-process worker) or "arq".
    queue_backend: str = "memory"
    redis_url: str = "redis://localhost:6379/0"

    database_url: str = "postgresql+asyncpg://spiderforge:spiderforge@localhost:5432/spiderforge"

    worker_concurrency: int = 4
    worker_poll_interval_s: float = 1.0
    scheduler_interval_s: float = 30.0

    # Distributed mode (two-node): run-worker normally embeds a scheduler;
    # worker-only machines set this false so exactly one scheduler exists.
    scheduler_enabled: bool = True

    # Browser gating: chromium pool starts unconditionally otherwise. A
    # browserless worker (false) registers only the static arq queue, so
    # requires_js jobs structurally never reach it.
    browser_enabled: bool = True

    # Distinct identity in logs and the build-info metric.
    worker_name: str = ""

    # Refuse to start when the deployed git sha does not match (deploy
    # consistency across machines; empty = no check).
    expected_sha: str = ""

    metrics_port: int = 8001
    metrics_host: str = "0.0.0.0"

    # The scheduler-only process serves its own metrics (the queue-age gauge)
    # on a dedicated port — the worker owns metrics_port (issue #91).
    scheduler_metrics_port: int = 8002

    otel_enabled: bool = False
    otel_exporter_endpoint: str = "http://localhost:4317"

    # arq job expiry: explicit, with a documented recovery policy (expired
    # jobs are always recreatable from crawl_state on the next scheduler
    # tick). arq's own default is 24h — too short for long backlogs.
    job_expire_days: int = 7

    # Bounded browser pool; low on memory-constrained hosts.
    browser_budget_total: int = 1

    # Raw-page retention: 0 keeps bodies forever. When enabled, only pages
    # whose ingestion_outbox row is COMMITTED (arachne archived + verified
    # them) are deleted — see docs/adrs/0005-outbox-aware-raw-retention.md.
    raw_retention_days: int = 0
    # Rows deleted per scheduler tick while retention drains its backlog:
    # 5000 per 30s tick clears ~250k old pages in ~25 min, keeping each
    # transaction's lock hold short so the live worker keeps inserting.
    raw_retention_batch_size: int = 5000

    @property
    def resolved_config_dir(self) -> Path:
        return self.config_dir if self.config_dir.is_absolute() else self.config_dir.resolve()
