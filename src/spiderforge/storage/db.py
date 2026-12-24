"""Async engine, session factory, and backend selection.

Sessions are short-lived and created per operation; ``expire_on_commit=False``
avoids surprise lazy I/O after commit.

Backends are selected by the ``database_url`` scheme: Postgres
(``postgresql+asyncpg://``, migrations via alembic) or SQLite
(``sqlite+aiosqlite://``, schema created on startup). Everything above the
repository sees only the StorageRepository protocol.
"""

from __future__ import annotations

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from spiderforge.contracts.errors import StorageError
from spiderforge.storage.models import Base
from spiderforge.storage.repository import PostgresRepository, SQLiteRepository, SqlRepository


def build_engine(database_url: str, *, pool_size: int = 5) -> AsyncEngine:
    if database_url.startswith("sqlite"):
        # SQLite has no server to pool against; a pool would only add
        # locking surprises across concurrent workers on one file.
        return create_async_engine(database_url)
    # jit=off per connection (issue #85): the prod server's JIT is broken
    # (llvmjit.so cannot load libLLVM-17.so.1) and intermittently aborts
    # complex plans — JSONB payload checks grind jobs to the arq timeout.
    # Same server_settings approach arachne already uses.
    return create_async_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=10,
        pool_pre_ping=True,
        connect_args={"server_settings": {"jit": "off"}},
    )


def build_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


def build_repository(
    session_factory: async_sessionmaker[AsyncSession],
) -> SqlRepository:
    """Pick the repository matching the bound engine's dialect."""
    bind = session_factory.kw.get("bind")
    dialect = getattr(bind, "dialect", None)
    name = getattr(dialect, "name", None)
    if name == "postgresql":
        return PostgresRepository(session_factory)
    if name == "sqlite":
        return SQLiteRepository(session_factory)
    raise StorageError(f"unsupported database_url backend: {name!r}")


def ensure_schema(engine: AsyncEngine) -> None:
    """Create tables for backends that have no migrations (SQLite).

    The aiosqlite engine cannot run DDL synchronously (its DBAPI adaptor
    needs a greenlet), so a plain pysqlite engine creates the schema in
    the same database file; the worker then connects through aiosqlite.
    Idempotent: existing tables are left alone.
    """
    from sqlalchemy import create_engine as create_sync_engine

    sync_engine = create_sync_engine(engine.url.set(drivername="sqlite+pysqlite"))
    try:
        Base.metadata.create_all(sync_engine)
    finally:
        sync_engine.dispose()
