"""Shadow mode: version bump -> parallel evaluation -> auto-promotion."""

from __future__ import annotations

from spiderforge.contracts.models import SiteConfig
from spiderforge.extraction import ExtractionEngine
from spiderforge.extraction.shadow import ShadowRunner


class FakeStorage:
    def __init__(self) -> None:
        self.active: SiteConfig | None = None
        self.stats: dict[str, int] = {}

    async def get_active_config(self, site_slug: str) -> SiteConfig | None:
        del site_slug
        return self.active

    async def set_active_config(self, site_slug: str, config: SiteConfig) -> None:
        del site_slug
        self.active = config

    async def get_shadow_stats(self, site_slug: str) -> dict[str, int]:
        del site_slug
        return dict(self.stats)

    async def set_shadow_stats(self, site_slug: str, stats: dict[str, int]) -> None:
        del site_slug
        self.stats = dict(stats)


def config(version: int = 1, selector: str = "article h1") -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "shadow-site",
            "name": "Shadow",
            "version": version,
            "base_url": "https://shadow.example.com",
            "urls": ["https://shadow.example.com/a"],
            "fields": [
                {
                    "name": "title",
                    "type": "str",
                    "required": True,
                    "strategies": [{"kind": "css", "selector": selector}],
                }
            ],
        }
    )


GOOD_HTML = b"<html><body><article><h1>Works</h1></article></body></html>"
BROKEN_HTML = b"<html><body><p>No h1 here</p></body></html>"


class TestShadowRunner:
    async def test_first_sighting_promotes_immediately(self) -> None:
        storage = FakeStorage()
        runner = ShadowRunner(ExtractionEngine(), storage)  # type: ignore[arg-type]
        decision = await runner.resolve(config(version=1))
        assert decision.store_config.version == 1
        assert decision.shadow_config is None
        assert storage.active is not None  # promoted immediately

    async def test_version_bump_enters_shadow(self) -> None:
        storage = FakeStorage()
        storage.active = config(version=1, selector="article h1")
        runner = ShadowRunner(ExtractionEngine(), storage)  # type: ignore[arg-type]
        decision = await runner.resolve(config(version=2, selector="h1"))
        # Storage still comes from the ACTIVE config.
        assert decision.store_config.version == 1
        assert decision.shadow_config is not None
        assert decision.shadow_config.version == 2

    async def test_equal_version_is_not_shadowed(self) -> None:
        storage = FakeStorage()
        storage.active = config(version=1)
        runner = ShadowRunner(ExtractionEngine(), storage)  # type: ignore[arg-type]
        decision = await runner.resolve(config(version=1))
        assert decision.shadow_config is None
        assert decision.store_config.version == 1

    async def test_promotes_after_min_batches_all_passed(self) -> None:
        storage = FakeStorage()
        storage.active = config(version=1, selector="article h1")
        runner = ShadowRunner(ExtractionEngine(), storage, min_batches=3)  # type: ignore[arg-type]
        shadow = config(version=2, selector="h1")
        for _ in range(3):
            await runner.evaluate(GOOD_HTML, storage.active, shadow)
        assert storage.active is not None
        assert storage.active.version == 2  # auto-promoted

    async def test_failing_shadow_never_promotes(self) -> None:
        storage = FakeStorage()
        storage.active = config(version=1, selector="article h1")
        runner = ShadowRunner(ExtractionEngine(), storage, min_batches=3)  # type: ignore[arg-type]
        shadow = config(version=2, selector=".nonexistent")
        for _ in range(5):
            await runner.evaluate(GOOD_HTML, storage.active, shadow)
        assert storage.active is not None
        assert storage.active.version == 1  # the losing shadow never ships

    async def test_mixed_batches_do_not_promote(self) -> None:
        storage = FakeStorage()
        storage.active = config(version=1, selector="article h1")
        runner = ShadowRunner(ExtractionEngine(), storage, min_batches=3)  # type: ignore[arg-type]
        shadow = config(version=2, selector="h1")
        await runner.evaluate(GOOD_HTML, storage.active, shadow)
        await runner.evaluate(BROKEN_HTML, storage.active, shadow)  # active also fails here
        await runner.evaluate(GOOD_HTML, storage.active, shadow)
        # 3 evaluated but only 2 passed -> no promotion
        assert storage.active is not None
        assert storage.active.version == 1
