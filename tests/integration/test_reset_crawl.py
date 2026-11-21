"""reset-crawl repository ops: count and clear crawl_state per site."""

from __future__ import annotations

from datetime import UTC, datetime

from spiderforge.contracts.models import CrawlState
from spiderforge.storage import PostgresRepository


def make_state(site_slug: str, url: str) -> CrawlState:
    return CrawlState(
        url=url,
        site_slug=site_slug,
        content_hash="f" * 64,
        next_due_at=datetime(2030, 1, 1, tzinfo=UTC),
    )


class TestResetCrawlState:
    async def test_clear_deletes_only_the_target_site(
        self, repository: PostgresRepository
    ) -> None:
        await repository.upsert_state(make_state("acme", "https://a.example/1"))
        await repository.upsert_state(make_state("acme", "https://a.example/2"))
        await repository.upsert_state(make_state("other", "https://o.example/1"))

        assert await repository.count_crawl_state("acme") == 2
        assert await repository.count_crawl_state("other") == 1

        cleared = await repository.clear_crawl_state("acme")

        assert cleared == 2
        assert await repository.count_crawl_state("acme") == 0
        assert await repository.get_state("https://a.example/1") is None
        assert await repository.get_state("https://a.example/2") is None
        # The other site is untouched.
        assert await repository.get_state("https://o.example/1") is not None

    async def test_clear_unknown_site_is_a_noop(self, repository: PostgresRepository) -> None:
        assert await repository.count_crawl_state("ghost") == 0
        assert await repository.clear_crawl_state("ghost") == 0
