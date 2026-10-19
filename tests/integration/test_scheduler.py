"""Scheduler: seeding, due scheduling, registry reload."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlState, CrawlStateEnum
from spiderforge.pipeline import Scheduler
from spiderforge.queue import MemoryQueue

SITE_YAML = """
slug: sched-site
name: Sched
base_url: http://127.0.0.1:1
urls:
  - http://127.0.0.1:1/page/a
  - http://127.0.0.1:1/page/b
fields:
  - name: title
    type: str
    strategies:
      - kind: css
        selector: h1
"""


class TestScheduler:
    async def test_seeds_unseen_urls(self, repository, tmp_path) -> None:
        registry = SiteRegistry(self._write(tmp_path, SITE_YAML))
        queue = MemoryQueue()
        scheduler = Scheduler(registry, queue, repository, interval_s=60.0)

        seeded = await scheduler.seed_sites()
        assert seeded == 2
        assert await queue.size() == 2

        # Second pass: URLs now have state (simulate crawl) -> nothing seeded.
        await repository.upsert_state(
            CrawlState(url="http://127.0.0.1:1/page/a", site_slug="sched-site")
        )
        seeded = await scheduler.seed_sites()
        assert seeded == 1  # only page/b still unseen

    async def test_schedules_only_due_states(self, repository, tmp_path) -> None:
        registry = SiteRegistry(self._write(tmp_path, SITE_YAML))
        queue = MemoryQueue()
        scheduler = Scheduler(registry, queue, repository, interval_s=60.0)

        await repository.upsert_state(
            CrawlState(
                url="http://127.0.0.1:1/page/a",
                site_slug="sched-site",
                next_due_at=datetime.now(UTC) - timedelta(minutes=5),
            )
        )
        await repository.upsert_state(
            CrawlState(
                url="http://127.0.0.1:1/page/b",
                site_slug="sched-site",
                next_due_at=datetime.now(UTC) + timedelta(hours=1),
            )
        )
        scheduled = await scheduler.schedule_due()
        assert scheduled == 1

    async def test_dead_urls_never_scheduled(self, repository, tmp_path) -> None:
        registry = SiteRegistry(self._write(tmp_path, SITE_YAML))
        queue = MemoryQueue()
        scheduler = Scheduler(registry, queue, repository, interval_s=60.0)

        await repository.upsert_state(
            CrawlState(
                url="http://127.0.0.1:1/page/a",
                site_slug="sched-site",
                state=CrawlStateEnum.DEAD,
                next_due_at=datetime.now(UTC) - timedelta(hours=99),
            )
        )
        assert await scheduler.schedule_due() == 0

    @staticmethod
    def _write(tmp_path, content: str):
        path = tmp_path / "sched-site.yaml"
        path.write_text(content)
        return tmp_path
