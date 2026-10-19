"""Selector health tracker: cooldown after sustained failures."""

from __future__ import annotations

from spiderforge.extraction import SelectorHealthTracker


class FakeStorage:
    def __init__(self) -> None:
        self.records: list[tuple[str, str, int, bool]] = []

    async def record_selector_health(
        self, site_slug: str, field: str, strategy_index: int, ok: bool
    ) -> None:
        self.records.append((site_slug, field, strategy_index, ok))


class TestSelectorHealthTracker:
    async def test_records_and_persists(self) -> None:
        storage = FakeStorage()
        tracker = SelectorHealthTracker(storage)  # type: ignore[arg-type]
        await tracker.record("site-a", "title", 0, ok=True, kind="jsonld")
        await tracker.record("site-a", "title", 0, ok=False, kind="jsonld")
        assert storage.records == [
            ("site-a", "title", 0, True),
            ("site-a", "title", 0, False),
        ]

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
