"""A generated wiki-ontd config crawls end to end: the fixture's on-this-day
JSON becomes records tagged with the site's language."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest_asyncio
from sqlalchemy import select

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent / "scripts"))

from generate_wiki_ontd import LanguageInfo, build_config, render_config

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob
from spiderforge.extraction import ExtractionEngine, SelectorHealthTracker
from spiderforge.http import StaticFetcher
from spiderforge.http.ratelimit import build_limiter
from spiderforge.http.robots import RobotsCache
from spiderforge.pipeline import CrawlWorker
from spiderforge.pipeline.stages import ExtractValidateStoreStage
from spiderforge.queue import MemoryQueue
from spiderforge.storage import SQLiteRepository
from spiderforge.storage.db import build_engine, build_session_factory, ensure_schema
from spiderforge.storage.models import RecordRow
from spiderforge.validation import ContractValidator, QuarantineGate
from tests.integration.fixture_server import FixtureServer


@pytest_asyncio.fixture
async def sqlite_repo(tmp_path: Path) -> SQLiteRepository:
    engine = build_engine(f"sqlite+aiosqlite:///{tmp_path / 'spiderforge.db'}")
    ensure_schema(engine)
    repo = SQLiteRepository(build_session_factory(engine))
    yield repo
    await engine.dispose()


def make_worker(repository, registry, http_client):
    limiter = build_limiter(registry.all())
    fetcher = StaticFetcher(http_client)
    health = SelectorHealthTracker(repository)
    engine = ExtractionEngine(health=health)
    stage = ExtractValidateStoreStage(
        repository, engine, ContractValidator(repository), QuarantineGate(repository)
    )
    return CrawlWorker(
        MemoryQueue(),
        repository,
        limiter,
        registry,
        fetcher,
        RobotsCache(http_client),
        content_stage=stage,
        concurrency=1,
    )


class TestGeneratedWikiOndConfig:
    async def test_generated_config_crawls_fixture_and_tags_language(
        self,
        fixture_server: FixtureServer,
        sqlite_repo: SQLiteRepository,
        http_client,
        tmp_path: Path,
    ) -> None:
        """The generator's exact output, pointed at the fixture's on-this-day
        endpoint, stores records carrying the language tag — including the
        BC year and the pages-less event default."""
        cfg = build_config(LanguageInfo("en", "English", "English", "ltr"))
        cfg["base_url"] = fixture_server.base_url
        cfg["urls"] = [f"{fixture_server.base_url}/api/ontd/1/1"]
        (tmp_path / "wiki-ontd-en.yaml").write_text(render_config(cfg))

        registry = SiteRegistry(tmp_path)
        worker = make_worker(sqlite_repo, registry, http_client)

        await worker.process(
            CrawlJob(site_slug="wiki-ontd-en", url=f"{fixture_server.base_url}/api/ontd/1/1")
        )

        async with sqlite_repo._sessions() as session:  # test-introspection only
            rows = (await session.execute(select(RecordRow))).scalars().all()
        assert len(rows) == 2
        by_text = {row.payload["text"]: row.payload for row in rows}
        assert by_text["Event one happened"]["year"] == 1901
        assert by_text["Event one happened"]["page_title"] == "Page One"
        assert by_text["Event two happened"]["year"] == -44  # BC
        assert by_text["Event two happened"]["page_title"] == ""
        for row in rows:
            assert row.payload["language"] == "en"
