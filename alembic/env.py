"""Async Alembic environment — runs migrations against the asyncpg URL."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import async_engine_from_config

from spiderforge.config.settings import Settings
from spiderforge.storage.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# Allow programmatic injection (tests); default to application settings.
if not config.get_main_option("sqlalchemy.url"):
    config.set_main_option("sqlalchemy.url", Settings().database_url)

target_metadata = Base.metadata


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:  # noqa: ANN001 - alembic API
    context.configure(connection=connection, target_metadata=target_metadata)
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations() -> None:
    """Run async migrations, tolerating a running event loop (tests)."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        asyncio.run(run_async_migrations())
    else:
        # Inside a running loop (e.g. pytest): migrate on a private loop
        # in a separate thread.
        import threading

        outcome: dict[str, BaseException | None] = {"error": None}

        def _thread_main() -> None:
            try:
                asyncio.run(run_async_migrations())
            except BaseException as exc:  # pragma: no cover - defensive
                outcome["error"] = exc

        thread = threading.Thread(target=_thread_main)
        thread.start()
        thread.join()
        if outcome["error"] is not None:  # pragma: no cover - defensive
            raise outcome["error"]


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations()
