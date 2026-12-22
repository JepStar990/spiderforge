"""GDELT discovery: query construction, parsing, seeding, politeness."""

from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlparse

from spiderforge.contracts.models import CrawlJob, CrawlState, SiteConfig
from spiderforge.pipeline.gdelt import (
    GdeltDiscovery,
    GdeltResponse,
    build_query_url,
    parse_articles,
)

ARTICLES_JSON = {
    "articles": [
        {
            "url": "https://news.example.com/articles/hello?utm_source=gdelt#top",
            "url_mobile": "https://amp.news.example.com/a",
            "title": "Hello",
            "seendate": "20261214T174500Z",
            "socialimage": "https://news.example.com/img.jpg",
            "domain": "news.example.com",
            "language": "English",
            "sourcecountry": "United Kingdom",
        },
        {
            "url": "mailto:editor@news.example.com",
            "title": "Mail",
            "seendate": "20261214T170000Z",
        },
        {
            "url": "https://news.example.com/articles/hello?utm_source=other#top",
            "title": "Duplicate",
            "seendate": "20261214T180000Z",
        },
        {
            "url": "https://news.example.com/articles/bare",
            "title": "Bare",
        },
    ]
}

EXPECTED_HELLO = {
    "title": "Hello",
    "seendate": "20261214T174500Z",
    "domain": "news.example.com",
    "socialimage": "https://news.example.com/img.jpg",
    "sourcecountry": "United Kingdom",
    "link": "https://news.example.com/articles/hello",
}


def make_site() -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "gdelt-eng",
            "name": "GDELT",
            "base_url": "https://www.gdeltproject.org",
            "language": "eng",
            "gdelt": {"sourcelang": "eng", "timespan": "1d", "max_records": 200},
            "fields": [
                {
                    "name": "title",
                    "type": "str",
                    "strategies": [{"kind": "json", "selector": "title"}],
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
        return CrawlState(url=url, site_slug="gdelt-eng")


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[CrawlJob] = []

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None:
        del browser
        self.jobs.append(job)


class SleepRecorder:
    def __init__(self) -> None:
        self.calls: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.calls.append(delay)


def make_discovery(**kwargs) -> GdeltDiscovery:
    return GdeltDiscovery(FakeStorage(set()), FakeQueue(), **kwargs)


class TestBuildQueryUrl:
    def test_default_params(self) -> None:
        url = build_query_url("https://api.example/doc", make_site().gdelt)
        parsed = urlparse(url)
        assert parsed.path == "/doc"
        qs = parse_qs(parsed.query)
        assert qs["query"] == ["sourcelang:eng"]
        assert qs["mode"] == ["artlist"]
        assert qs["format"] == ["json"]
        assert qs["timespan"] == ["1d"]
        assert qs["maxrecords"] == ["200"]
        assert qs["sort"] == ["DateDesc"]

    def test_custom_timespan_and_records(self) -> None:
        site = make_site()
        site.gdelt.timespan = "7d"
        site.gdelt.max_records = 250
        qs = parse_qs(urlparse(build_query_url("https://x", site.gdelt)).query)
        assert qs["timespan"] == ["7d"]
        assert qs["maxrecords"] == ["250"]


class TestParseArticles:
    def test_full_article_metadata(self) -> None:
        found = parse_articles(json.dumps(ARTICLES_JSON).encode())
        assert found["https://news.example.com/articles/hello"] == EXPECTED_HELLO

    def test_non_http_url_dropped(self) -> None:
        found = parse_articles(json.dumps(ARTICLES_JSON).encode())
        assert not any("mailto" in u for u in found)

    def test_missing_optional_fields_are_absent(self) -> None:
        found = parse_articles(json.dumps(ARTICLES_JSON).encode())
        bare = found["https://news.example.com/articles/bare"]
        assert bare == {
            "title": "Bare",
            "link": "https://news.example.com/articles/bare",
        }
        assert all(isinstance(v, str) and v for v in bare.values())

    def test_duplicate_cleaned_link_first_wins(self) -> None:
        found = parse_articles(json.dumps(ARTICLES_JSON).encode())
        hello = found["https://news.example.com/articles/hello"]
        assert hello["title"] == "Hello"

    def test_empty_and_garbage_parse_to_nothing(self) -> None:
        assert parse_articles(b"{}") == {}
        assert parse_articles(b'{"articles": []}') == {}
        assert parse_articles(b"not json") == {}
        assert parse_articles(b'{"articles": "nope"}') == {}
        assert parse_articles(b"[1, 2]") == {}


class TestSeed:
    async def test_seed_attaches_document_meta(self) -> None:
        async def ok(url: str):
            return GdeltResponse(200, "application/json; charset=utf-8",
                                 json.dumps(ARTICLES_JSON).encode())

        queue = FakeQueue()
        discovery = GdeltDiscovery(
            FakeStorage(set()), queue, fetch=ok, min_interval_s=0.0
        )
        enqueued = await discovery.seed(make_site())
        assert enqueued == 2
        hello = next(j for j in queue.jobs if j.url.endswith("/hello"))
        assert hello.kind == "discover"
        assert hello.document_meta == EXPECTED_HELLO

    async def test_known_urls_are_not_reenqueued(self) -> None:
        async def ok(url: str):
            return GdeltResponse(200, "application/json", json.dumps(ARTICLES_JSON).encode())

        storage = FakeStorage({"https://news.example.com/articles/hello"})
        discovery = GdeltDiscovery(
            storage, FakeQueue(), fetch=ok, min_interval_s=0.0
        )
        assert await discovery.seed(make_site()) == 1

    async def test_no_gdelt_block_is_a_noop(self) -> None:
        plain = SiteConfig.model_validate(
            {
                "slug": "plain",
                "name": "Plain",
                "base_url": "https://x.example.com",
                "urls": ["https://x.example.com/a"],
                "fields": [
                    {
                        "name": "t",
                        "type": "str",
                        "strategies": [{"kind": "css", "selector": "h1"}],
                    }
                ],
            }
        )
        discovery = make_discovery(min_interval_s=0.0)
        assert await discovery.seed(plain) == 0

    async def test_empty_result_enqueues_nothing(self) -> None:
        async def empty(url: str):
            return GdeltResponse(200, "application/json", b"{}")

        discovery = make_discovery(fetch=empty, min_interval_s=0.0)
        assert await discovery.seed(make_site()) == 0

    async def test_expansion_is_cached_for_the_day(self) -> None:
        calls = 0

        async def ok(url: str):
            nonlocal calls
            calls += 1
            return GdeltResponse(200, "application/json", b'{"articles": []}')

        discovery = make_discovery(fetch=ok, min_interval_s=0.0)
        site = make_site()
        await discovery.seed(site)
        await discovery.seed(site)
        assert calls == 1


class TestPoliteness:
    async def test_429_then_success_enqueues(self) -> None:
        responses = [
            GdeltResponse(429, "text/plain", b"too many requests"),
            GdeltResponse(200, "application/json", json.dumps(ARTICLES_JSON).encode()),
        ]

        async def flaky(url: str):
            return responses.pop(0)

        sleep = SleepRecorder()
        discovery = make_discovery(fetch=flaky, sleep=sleep, min_interval_s=0.0)
        assert await discovery.seed(make_site()) == 2
        assert sleep.calls == [5.0]  # one backoff, no min-interval waits

    async def test_429_exhaustion_enqueues_nothing(self) -> None:
        async def throttled(url: str):
            return GdeltResponse(429, "text/plain", b"no")

        sleep = SleepRecorder()
        discovery = make_discovery(fetch=throttled, sleep=sleep, min_interval_s=0.0)
        assert await discovery.seed(make_site()) == 0
        assert sleep.calls == [5.0, 10.0, 20.0]

    async def test_plain_text_200_is_an_error(self) -> None:
        async def plain(url: str):
            return GdeltResponse(200, "text/html", b"Invalid/Unsupported Language.")

        sleep = SleepRecorder()
        discovery = make_discovery(fetch=plain, sleep=sleep, min_interval_s=0.0)
        assert await discovery.seed(make_site()) == 0

    async def test_failed_query_cache_recovers_in_minutes(self) -> None:
        """A failed daily query caches {} with a backdated timestamp so the
        next call within ~15 min re-queries instead of waiting 24h."""
        async def throttled(url: str):
            return GdeltResponse(429, "text/plain", b"no")

        discovery = make_discovery(fetch=throttled, sleep=SleepRecorder(),
                                   min_interval_s=0.0)
        assert await discovery.entries(make_site()) == {}
        ts, cached = discovery._cache["gdelt-eng"]
        backdated = time.monotonic() - ts
        assert cached == {}
        # _TTL_S - _FAIL_RETRY_S = 85500s: recovery in ~15 min, not 24h.
        assert 85400.0 < backdated < 85600.0

    async def test_min_interval_spaces_requests(self) -> None:
        calls = 0

        async def ok(url: str):
            nonlocal calls
            calls += 1
            return GdeltResponse(200, "application/json", b'{"articles": []}')

        sleep = SleepRecorder()
        discovery = make_discovery(fetch=ok, sleep=sleep, min_interval_s=5.0)
        site = make_site()
        await discovery.entries(site)  # first: no wait
        site2 = make_site()
        site2.slug = "gdelt-fra"
        await discovery.entries(site2)
        assert calls == 2
        assert sleep.calls and sleep.calls[0] >= 4.9  # spacing before request 2
