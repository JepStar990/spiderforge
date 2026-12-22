"""Link discovery: followability filtering and enqueue semantics."""

from __future__ import annotations

from spiderforge.contracts.models import (
    CrawlJob,
    CrawlState,
    DiscoveryConfig,
    FetchResult,
    SiteConfig,
)
from spiderforge.pipeline.discovery import LinkDiscovery


def make_site(**overrides: object) -> SiteConfig:
    base: dict[str, object] = {
        "slug": "demo",
        "name": "Demo",
        "base_url": "https://demo.example.com",
        "urls": ["https://demo.example.com/a"],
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


def result_with_links(body: str, url: str = "https://demo.example.com/catalog") -> FetchResult:
    return FetchResult(url=url, status_code=200, body=body.encode())


HTML = """
<html><body>
  <a href="/products/rug">rug</a>
  <a href="https://demo.example.com/products/lamp">lamp</a>
  <a href="/products/rug#reviews">rug fragment</a>
  <a href="mailto:x@example.com">mail</a>
  <a href="https://other.example.com/products/stolen">off-site</a>
  <a href="javascript:void(0)">js</a>
  <a href="/cart">cart</a>
  <a href="/products/secret">secret</a>
</body></html>
"""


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

    async def get(self) -> CrawlJob | None:  # unused by discovery
        return None

    async def ack(self, job: CrawlJob) -> None:
        del job

    async def nack(self, job: CrawlJob, delay_s: float) -> None:
        del job, delay_s

    async def size(self) -> int:
        return len(self.jobs)


def make_discovery(
    config: SiteConfig, *, known: set[str] | None = None
) -> tuple[LinkDiscovery, FakeStorage, FakeQueue]:
    storage = FakeStorage(known or set())
    queue = FakeQueue()
    return LinkDiscovery(storage, queue), storage, queue


class TestFollowable:
    def test_scheme_domain_and_globs(self) -> None:
        discovery = DiscoveryConfig()
        site = make_site()
        assert LinkDiscovery._followable("https://demo.example.com/x", site, discovery)
        assert not LinkDiscovery._followable("mailto:x@example.com", site, discovery)
        assert not LinkDiscovery._followable("javascript:void(0)", site, discovery)
        assert not LinkDiscovery._followable("ftp://demo.example.com/x", site, discovery)
        assert not LinkDiscovery._followable("https://other.example.com/x", site, discovery)

    def test_allow_and_deny(self) -> None:
        site = make_site()
        scoped = DiscoveryConfig(
            allow=["*/products/*"],
            deny=["*/products/secret*"],
        )
        assert LinkDiscovery._followable("https://demo.example.com/products/rug", site, scoped)
        assert not LinkDiscovery._followable("https://demo.example.com/cart", site, scoped)
        assert not LinkDiscovery._followable(
            "https://demo.example.com/products/secret", site, scoped
        )


class TestDiscover:
    async def test_enqueues_matching_unseen_links(self) -> None:
        scoped = DiscoveryConfig(
            allow=["*/products/*"],
            deny=["*/cart", "*/products/secret*"],
        )
        site = make_site(discovery=scoped)
        discovery, _, queue = make_discovery(site)
        enqueued = await discovery.discover(result_with_links(HTML), site)

        urls = {job.url for job in queue.jobs}
        assert enqueued == 2
        assert urls == {
            "https://demo.example.com/products/rug",
            "https://demo.example.com/products/lamp",
        }
        assert all(job.kind == "discover" for job in queue.jobs)

    async def test_known_urls_are_not_reenqueued(self) -> None:
        scoped = DiscoveryConfig(
            allow=["*/products/*"],
            deny=["*/cart", "*/products/secret*"],
        )
        site = make_site(discovery=scoped)
        discovery, _, queue = make_discovery(
            site, known={"https://demo.example.com/products/rug"}
        )
        await discovery.discover(result_with_links(HTML), site)
        urls = {job.url for job in queue.jobs}
        assert "https://demo.example.com/products/rug" not in urls
        assert "https://demo.example.com/products/lamp" in urls

    async def test_per_page_cap(self) -> None:
        scoped = DiscoveryConfig(
            allow=["*/products/*"],
            deny=["*/cart", "*/products/secret*"],
            max_new_urls_per_page=1,
        )
        site = make_site(discovery=scoped)
        discovery, _, queue = make_discovery(site)
        await discovery.discover(result_with_links(HTML), site)
        assert len(queue.jobs) == 1

    async def test_zero_cap_disables_following(self) -> None:
        scoped = DiscoveryConfig(
            allow=["*/products/*"],
            deny=["*/cart", "*/products/secret*"],
            max_new_urls_per_page=0,
        )
        site = make_site(discovery=scoped)
        discovery, _, queue = make_discovery(site)
        await discovery.discover(result_with_links(HTML), site)
        assert queue.jobs == []

    async def test_disabled_config_enqueues_nothing(self) -> None:
        site = make_site()
        discovery, _, queue = make_discovery(site)
        assert await discovery.discover(result_with_links(HTML), site) == 0
        assert queue.jobs == []

    async def test_empty_body_enqueues_nothing(self) -> None:
        site = make_site(discovery=DiscoveryConfig())
        discovery, _, queue = make_discovery(site)
        assert await discovery.discover(result_with_links(""), site) == 0
        assert queue.jobs == []
