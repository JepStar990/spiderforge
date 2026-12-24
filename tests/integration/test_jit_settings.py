"""Worker Postgres connections disable the server JIT (issue #85).

The prod server's JIT is broken (llvmjit.so cannot load libLLVM-17.so.1) and
intermittently aborts complex plans — JSONB payload checks grind jobs to the
arq timeout. Every spiderforge Postgres connection must set jit=off, the same
approach arachne already uses.
"""

from __future__ import annotations

from sqlalchemy import text

from spiderforge.storage.db import build_engine


async def test_postgres_engine_sets_jit_off(db_url: str) -> None:
    engine = build_engine(db_url)
    try:
        async with engine.connect() as conn:
            assert (await conn.execute(text("SHOW jit"))).scalar() == "off"
    finally:
        await engine.dispose()
