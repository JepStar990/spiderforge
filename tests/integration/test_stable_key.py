"""stable_key round trip: computed identity lands in the records table."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import create_async_engine

from spiderforge.contracts.models import CrawlState, ScrapedRecord
from spiderforge.storage import PostgresRepository
from spiderforge.storage.db import build_session_factory
from spiderforge.storage.models import RecordRow


class TestStableKeyStorage:
    async def test_saved_record_keeps_its_stable_key(
        self, db_url: str, repository: PostgresRepository
    ) -> None:
        record = ScrapedRecord(
            site_slug="stable-site",
            url="https://shop.example.com/products/rug-20261119",
            fetched_at=datetime.now(UTC),
            payload={"price_cents": 1799},
            record_hash="a" * 64,
            stable_key="rug",
        )
        state = CrawlState(
            url=record.url,
            site_slug=record.site_slug,
            content_hash="b" * 64,
        )
        await repository.save_records([record], state)

        engine = create_async_engine(db_url)
        try:
            sessions = build_session_factory(engine)
            async with sessions() as session:
                row = (
                    await session.execute(
                        select(RecordRow).where(RecordRow.stable_key == "rug")
                    )
                ).scalar_one()
                assert row.url.endswith("rug-20261119")
                assert row.stable_key == "rug"
        finally:
            await engine.dispose()
