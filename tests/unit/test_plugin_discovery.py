"""Plugin discovery: frontier URLs from parser plugins, with the same
guardrails as link discovery (scheme/domain, fragments, seen-state)."""

from __future__ import annotations

from tests.unit.fake_plugin import ScriptedFrontierPlugin

from spiderforge.contracts.models import CrawlJob, CrawlState, FetchResult, SiteConfig
from spiderforge.extraction import PluginRegistry
from spiderforge.pipeline.plugin_discovery import PluginDiscovery

PLUGIN_PATH = "tests.unit.fake_plugin.ScriptedFrontierPlugin"


def make_site(**overrides: object) -> SiteConfig:
    base: dict[str, object] = {
        "slug": "demo",
        "name": "Demo",
        "base_url": "https://demo.example.com",
        "urls": ["https://demo.example.com/a"],
        "parser_plugin": PLUGIN_PATH,
        "fields": [
            {
                "name": "title",
                "type": "str",
                "strategies": [{"kind": "css", "selector": "h1"}],
            }
        ],
    }
    base.update(overrides)
    return SiteConfig.model_validate(base)


def result(body: str = "<html></html>") -> FetchResult:
    return FetchResult(
        url="https://demo.example.com/catalog", status_code=200, body=body.encode()
    )


class FakeStorage:
    def __init__(self, known: set[str]) -> None:
        self.known = known

    async def get_state(self, url: str) -> CrawlState | None:
        if url not in self.known:
            return None
        return CrawlState(url=url, site_slug="demo")


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[CrawlJob] = []

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None:
        del browser
        self.jobs.append(job)


def make_plugin_discovery(
    config: SiteConfig,
    scripted: list[str] | None,
    *,
    known: set[str] | None = None,
) -> tuple[PluginDiscovery, FakeStorage, FakeQueue]:
    ScriptedFrontierPlugin.urls = scripted
    registry = PluginRegistry()
    registry.load(PLUGIN_PATH)
    storage = FakeStorage(known or set())
    queue = FakeQueue()
    return PluginDiscovery(registry, storage, queue), storage, queue


class TestFollowable:
    def test_scheme_and_domain_only(self) -> None:
        site = make_site()
        assert PluginDiscovery._followable("https://demo.example.com/x", site)
        assert PluginDiscovery._followable("http://demo.example.com/x", site)
        assert not PluginDiscovery._followable("https://other.example.com/x", site)
        assert not PluginDiscovery._followable("mailto:x@example.com", site)
        assert not PluginDiscovery._followable("ftp://demo.example.com/x", site)


class TestDiscover:
    async def test_enqueues_plugin_urls_as_discover_jobs(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(
            site, ["/extra/a", "https://demo.example.com/extra/b"]
        )

        enqueued = await discovery.discover(result(), site)

        assert enqueued == 2
        assert {job.url for job in queue.jobs} == {
            "https://demo.example.com/extra/a",
            "https://demo.example.com/extra/b",
        }
        assert all(job.kind == "discover" for job in queue.jobs)

    async def test_none_disables_discovery(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(site, None)
        assert await discovery.discover(result(), site) == 0
        assert queue.jobs == []

    async def test_empty_list_enqueues_nothing(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(site, [])
        assert await discovery.discover(result(), site) == 0
        assert queue.jobs == []

    async def test_off_site_and_bad_scheme_filtered(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(
            site,
            ["https://other.example.com/x", "mailto:x@example.com", "/ok"],
        )
        await discovery.discover(result(), site)
        assert {job.url for job in queue.jobs} == {"https://demo.example.com/ok"}

    async def test_fragments_stripped_and_duplicates_dropped(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(site, ["/a#reviews", "/a", "/b"])
        await discovery.discover(result(), site)
        assert [job.url for job in queue.jobs] == [
            "https://demo.example.com/a",
            "https://demo.example.com/b",
        ]

    async def test_known_urls_are_not_reenqueued(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(
            site, ["/a", "/b"], known={"https://demo.example.com/a"}
        )
        await discovery.discover(result(), site)
        assert [job.url for job in queue.jobs] == ["https://demo.example.com/b"]

    async def test_empty_hrefs_are_ignored(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(site, ["", "   "])
        assert await discovery.discover(result(), site) == 0
        assert queue.jobs == []

    async def test_no_parser_plugin_enqueues_nothing(self) -> None:
        site = make_site(parser_plugin=None)
        discovery, _, queue = make_plugin_discovery(site, ["/a"])
        assert await discovery.discover(result(), site) == 0
        assert queue.jobs == []

    async def test_unloadable_plugin_enqueues_nothing(self) -> None:
        site = make_site(parser_plugin="broken.path.Class")
        registry = PluginRegistry()
        discovery = PluginDiscovery(registry, FakeStorage(set()), FakeQueue())
        assert await discovery.discover(result(), site) == 0

    async def test_none_body_enqueues_nothing(self) -> None:
        site = make_site()
        discovery, _, queue = make_plugin_discovery(site, ["/a"])
        no_body = FetchResult(url="https://demo.example.com/catalog", status_code=200)
        assert await discovery.discover(no_body, site) == 0
        assert queue.jobs == []
