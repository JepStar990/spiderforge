"""API discovery: paging through search endpoints, URL harvesting, caching."""

from __future__ import annotations

import json

from spiderforge.contracts.models import CrawlJob, CrawlState, SiteConfig
from spiderforge.pipeline.api_discovery import ApiDiscovery

SEARCH_JSON = {
    "search": {
        "data": [
            {"path": "/women/shorts/denim/1777845", "short_name": "Denim Short"},
            {"path": "/kids/accessories/ottoman/1751481", "short_name": "Ottoman"},
        ]
    }
}

SISTER_JSON = {
    "search": {
        "data": [
            {"path": "/women/shorts/denim/1777845"},
            {"path": "https://sister.example.com/products/rug"},
        ]
    }
}


def make_site(max_pages: int = 2) -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "shop",
            "name": "Shop",
            "base_url": "https://shop.example.com",
            "api_discovery": {
                "url_template": "https://api.shop.example.com/search?page={page}",
                "url_field": "search.data[].path",
                "max_pages": max_pages,
            },
            "fields": [
                {
                    "name": "title",
                    "type": "str",
                    "strategies": [{"kind": "css", "selector": "h1"}],
                }
            ],
        }
    )


class FakeStorage:
    def __init__(self, known: set[str]) -> None:
        self.known = known

    async def get_state(self, url: str) -> CrawlState | None:
        if url not in self.known:
            return None
        return CrawlState(url=url, site_slug="shop")


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[CrawlJob] = []

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None:
        del browser
        self.jobs.append(job)


class TestApiDiscovery:
    async def test_pages_through_endpoint_and_enqueues_urls(self) -> None:
        calls: list[str] = []

        async def fake_fetch(url: str, **kwargs) -> bytes:
            calls.append(url)
            return json.dumps(SEARCH_JSON).encode()

        queue = FakeQueue()
        discovery = ApiDiscovery(FakeStorage(set()), queue, fetch=fake_fetch)
        enqueued = await discovery.seed(make_site())

        assert enqueued == 2
        assert calls == [
            "https://api.shop.example.com/search?page=1",
            "https://api.shop.example.com/search?page=2",
        ]
        assert {j.url for j in queue.jobs} == {
            "https://shop.example.com/women/shorts/denim/1777845",
            "https://shop.example.com/kids/accessories/ottoman/1751481",
        }
        assert all(j.kind == "discover" for j in queue.jobs)

    async def test_known_urls_are_not_reenqueued(self) -> None:
        async def fake_fetch(url: str, **kwargs) -> bytes:
            return json.dumps(SEARCH_JSON).encode()

        known = {"https://shop.example.com/women/shorts/denim/1777845"}
        queue = FakeQueue()
        discovery = ApiDiscovery(FakeStorage(known), queue, fetch=fake_fetch)
        enqueued = await discovery.seed(make_site(max_pages=1))

        assert enqueued == 1
        assert [j.url for j in queue.jobs] == [
            "https://shop.example.com/kids/accessories/ottoman/1751481"
        ]

    async def test_off_site_urls_are_dropped(self) -> None:
        async def fake_fetch(url: str, **kwargs) -> bytes:
            return json.dumps(SISTER_JSON).encode()

        queue = FakeQueue()
        discovery = ApiDiscovery(FakeStorage(set()), queue, fetch=fake_fetch)
        enqueued = await discovery.seed(make_site(max_pages=1))

        assert enqueued == 1
        assert [j.url for j in queue.jobs] == [
            "https://shop.example.com/women/shorts/denim/1777845"
        ]

    async def test_harvest_is_cached_for_the_day(self) -> None:
        calls = 0

        async def fake_fetch(url: str, **kwargs) -> bytes:
            nonlocal calls
            calls += 1
            return json.dumps(SEARCH_JSON).encode()

        queue = FakeQueue()
        discovery = ApiDiscovery(FakeStorage(set()), queue, fetch=fake_fetch)
        site = make_site(max_pages=1)
        await discovery.seed(site)
        await discovery.seed(site)
        assert calls == 1

    async def test_post_discovery_substitutes_page_in_body_and_sends_headers(self) -> None:
        seen: dict = {}

        async def fake_fetch(url: str, **kwargs) -> bytes:
            seen["url"] = url
            seen["method"] = kwargs.get("method")
            seen["body"] = kwargs.get("body")
            seen["headers"] = kwargs.get("headers")
            return json.dumps(SEARCH_JSON).encode()

        base = make_site(max_pages=1)
        site = SiteConfig.model_validate(
            {
                **base.model_dump(mode="json"),
                "api_discovery": {
                    "url_template": "https://api.shop.example.com/graphql",
                    "url_field": "search.data[].path",
                    "max_pages": 1,
                    "method": "POST",
                    "headers": {"store": "en_za"},
                    "body_template": '{"query": "{ products(page: {page}) }"}',
                },
            }
        )
        queue = FakeQueue()
        discovery = ApiDiscovery(FakeStorage(set()), queue, fetch=fake_fetch)
        enqueued = await discovery.seed(site)

        assert enqueued == 2
        assert seen == {
            "url": "https://api.shop.example.com/graphql",
            "method": "POST",
            "body": '{"query": "{ products(page: 1) }"}',
            "headers": {"store": "en_za"},
        }

    async def test_no_api_discovery_declared_is_a_noop(self) -> None:
        site = make_site()
        site = SiteConfig.model_validate(
            {**site.model_dump(mode="json"), "api_discovery": None}
        )
        queue = FakeQueue()
        discovery = ApiDiscovery(FakeStorage(set()), queue)
        assert await discovery.seed(site) == 0
        assert queue.jobs == []
