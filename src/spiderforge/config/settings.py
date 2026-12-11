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

    metrics_port: int = 8001

    otel_enabled: bool = False
    otel_exporter_endpoint: str = "http://localhost:4317"

    # Bounded browser pool; low on memory-constrained hosts.
    browser_budget_total: int = 1

    # Raw-page retention: 0 keeps bodies forever (the operator offloads to
    # cloud storage and may later set a server-side cleanup window, e.g. 3).
    raw_retention_days: int = 0

    @property
    def resolved_config_dir(self) -> Path:
        return self.config_dir if self.config_dir.is_absolute() else self.config_dir.resolve()
