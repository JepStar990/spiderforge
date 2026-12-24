"""Shared test fixtures: test database, fixture HTTP server, repository."""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from tests.integration.fixture_server import FixtureServer, ProxyServer

TEST_DB_URL = (
    "postgresql+asyncpg://spiderforge:spiderforge@localhost:5432/spiderforge_test"
)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def db_url() -> str:
    """Create the test database once and migrate it to head."""
    import asyncpg

    sys_conn = await asyncpg.connect(
        "postgresql://spiderforge:spiderforge@localhost:5432/postgres"
    )
    exists = await sys_conn.fetchval(
        "SELECT 1 FROM pg_database WHERE datname = 'spiderforge_test'"
    )
    if not exists:
        await sys_conn.execute("CREATE DATABASE spiderforge_test")
    await sys_conn.close()

    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig

    ini_path = Path(__file__).resolve().parent.parent / "alembic.ini"  # noqa: ASYNC240
    cfg = AlembicConfig(str(ini_path))
    cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
    alembic_command.upgrade(cfg, "head")
    # arachne's ingestion_outbox lives only where its trigger runs (prod).
    # Retention tests need the same table; the mirror carries exactly the
    # two columns spiderforge's outbox-aware delete reads.
    conn = await asyncpg.connect(TEST_DB_URL.replace("+asyncpg", ""))
    await conn.execute(
        "CREATE TABLE IF NOT EXISTS ingestion_outbox ("
        "raw_pages_id BIGINT NOT NULL, status VARCHAR(16) NOT NULL)"
    )
    await conn.close()
    return TEST_DB_URL


@pytest_asyncio.fixture
async def repository(db_url: str):
    """Repository bound to the test database. Tables truncated per test."""
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import create_async_engine

    from spiderforge.storage import PostgresRepository
    from spiderforge.storage.db import build_session_factory

    engine = create_async_engine(db_url, pool_size=5)
    sessions = build_session_factory(engine)
    repo = PostgresRepository(sessions)

    async with sessions() as session:
        await session.execute(
            text(
                "TRUNCATE crawl_state, records, quarantine, selector_health, "
                "site_meta, raw_pages, ingestion_outbox"
            )
        )
        await session.commit()

    yield repo
    await engine.dispose()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def fixture_server() -> FixtureServer:
    server = FixtureServer()
    await server.start()
    yield server
    await server.stop()


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def proxy_server() -> ProxyServer:
    server = ProxyServer()
    await server.start()
    yield server
    await server.stop()


@pytest.fixture(autouse=True)
def _reset_server(fixture_server: FixtureServer, proxy_server: ProxyServer) -> None:
    """Every test starts from a clean, deterministic server state."""
    fixture_server.reset()
    proxy_server.hits = 0


@pytest_asyncio.fixture
async def http_client():
    import httpx

    client = httpx.AsyncClient(http2=False)
    yield client
    await client.aclose()
