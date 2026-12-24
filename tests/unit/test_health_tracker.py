"""Selector health tracker: cooldown after sustained failures, batched flush."""

from __future__ import annotations

from spiderforge.extraction import SelectorHealthTracker
from spiderforge.ports import SelectorHealthDelta


class FakeStorage:
    def __init__(self) -> None:
        self.batches: list[list[SelectorHealthDelta]] = []

    async def record_selector_health_batch(
        self, entries: list[SelectorHealthDelta]
    ) -> None:
        self.batches.append(entries)


class TestSelectorHealthTracker:
    async def test_record_aggregates_until_flush(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(storage)  # type: ignore[arg-type]
        await tracker.record("site-a", "title", 0, ok=True, kind="jsonld")
        await tracker.record("site-a", "title", 0, ok=False, kind="jsonld")
        assert storage.batches == []  # nothing persisted per call
        await tracker.flush()
        assert storage.batches == [
            [
                SelectorHealthDelta(
                    site_slug="site-a",
                    field="title",
                    strategy_index=0,
                    successes=1,
                    failures=1,
                    last_ok=False,
                    consecutive_delta=1,  # the trailing failure
                )
            ]
        ]

    async def test_flush_resets_pending_and_empty_flush_is_noop(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(storage)  # type: ignore[arg-type]
        await tracker.record("site-a", "title", 0, ok=True, kind="jsonld")
        await tracker.flush()
        assert len(storage.batches) == 1
        await tracker.flush()
        assert len(storage.batches) == 1  # nothing new to write

    async def test_batch_ending_in_success_resets_the_streak(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(storage)  # type: ignore[arg-type]
        for _ in range(3):
            await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.record("site-a", "title", 0, ok=True, kind="css")
        await tracker.flush()
        assert storage.batches[0][0].failures == 3
        assert storage.batches[0][0].successes == 1
        assert storage.batches[0][0].last_ok is True
        assert storage.batches[0][0].consecutive_delta == 0  # streak reset

    async def test_mid_batch_success_keeps_only_trailing_failures(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(storage)  # type: ignore[arg-type]
        for _ in range(3):
            await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.record("site-a", "title", 0, ok=True, kind="css")
        await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.flush()
        # 5 failures + 1 success; the streak restarted at the success, so
        # only the 2 trailing failures extend the persisted streak.
        assert storage.batches[0][0].failures == 5
        assert storage.batches[0][0].consecutive_delta == 2

    async def test_no_success_delta_is_net_change_since_batch_start(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(storage)  # type: ignore[arg-type]
        # A previous batch left the runtime streak at 2.
        await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.flush()
        await tracker.flush()  # noop
        # New batch: three more failures, no success — delta is 3.
        for _ in range(3):
            await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.flush()
        assert storage.batches[1][0].consecutive_delta == 3

    async def test_disabled_after_sustained_failures(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(
            storage, unhealthy_threshold=3, cooldown_s=300.0  # type: ignore[arg-type]
        )
        for _ in range(3):
            await tracker.record("site-a", "price", 1, ok=False, kind="css")
        assert tracker.is_disabled("site-a", "price", 1)

    async def test_success_resets_consecutive_failures(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(storage)  # type: ignore[arg-type]
        for _ in range(49):
            await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.record("site-a", "title", 0, ok=True, kind="css")
        assert not tracker.is_disabled("site-a", "title", 0)

    async def test_other_fields_unaffected(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(
            storage, unhealthy_threshold=2, cooldown_s=300.0  # type: ignore[arg-type]
        )
        await tracker.record("site-a", "title", 0, ok=False, kind="css")
        await tracker.record("site-a", "title", 0, ok=False, kind="css")
        assert tracker.is_disabled("site-a", "title", 0)
        assert not tracker.is_disabled("site-a", "price", 0)
