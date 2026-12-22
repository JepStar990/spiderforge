"""Feed ingestion: RSS/Atom/RDF parsing, link cleanup, dedupe, caching,
and feed-extract entry metadata."""

from __future__ import annotations

import httpx
import respx

from spiderforge.contracts.models import CrawlJob, CrawlState, SiteConfig
from spiderforge.pipeline.feeds import (
    FeedIngestion,
    clean_feed_link,
    feed_entries,
    feed_links,
)

RSS_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>News</title>
<item><title>Rug</title><link>https://news.example.com/articles/rug</link></item>
<item><title>Lamp</title><link>https://news.example.com/articles/lamp</link></item>
<item><title>Desk</title><link>https://news.example.com/articles/desk</link></item>
</channel></rss>"""

ATOM_XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
<title>News</title>
<entry><title>Rug</title><link rel="alternate" href="https://news.example.com/articles/rug"/></entry>
<entry><title>No link</title><summary>dropped</summary></entry>
</feed>"""

# RSS 1.0 / RDF — DW's rdf.dw.com shape.
RDF_XML = """<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns="http://purl.org/rss/1.0/">
<channel rdf:about="https://news.example.com"><title>News</title></channel>
<item rdf:about="https://news.example.com/articles/rug"><title>Rug</title>
<link>https://news.example.com/articles/rug</link></item>
</rdf:RDF>"""

# A feed pointing at foreign and sister properties — crawling those under
# this site's config would run the wrong selectors on foreign pages.
MIXED_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>News</title>
<item><title>Rug</title><link>https://news.example.com/articles/rug</link></item>
<item><title>Sister</title><link>https://sister.example.com/articles/bed</link></item>
<item><title>Other</title><link>https://news.other.com/articles/sofa</link></item>
<item><title>Mail</title><link>mailto:editor@news.example.com</link></item>
<item><title>Tracked</title><link>https://news.example.com/articles/rug?utm_source=feed&amp;ocid=abc#top</link></item>
</channel></rss>"""

# Malformed but recoverable: the feed is truncated mid-item, the earlier
# item still parses (the kind of breakage real feeds exhibit).
BOZO_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>News</title>
<item><title>Rug</title><link>https://news.example.com/articles/rug</link></item>
<item><title>Broken</title><link>https://news.example.com/"""

# Entries carrying the metadata feed-extract mode records from.
META_RSS_XML = """<?xml version="1.0"?>
<rss version="2.0"><channel><title>News</title>
<item><title>Rug</title>
<link>https://news.example.com/articles/rug?utm_source=feed#top</link>
<pubDate>Wed, 10 Dec 2026 10:00:00 +0200</pubDate>
<description>Summary for rug</description>
<guid>rug-123</guid>
<author>editor@news.example.com (Editor)</author></item>
<item><title>Bare</title>
<link>https://news.example.com/articles/bare</link></item>
</channel></rss>"""

META_ATOM_XML = """<?xml version="1.0" encoding="utf-8"?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>News</title>
<entry><title>Lamp</title>
<link rel="alternate" href="https://news.example.com/articles/lamp"/>
<published>2026-12-10T08:00:00Z</published>
<updated>2026-12-11T08:00:00Z</updated>
<summary>Summary for lamp</summary>
<author><name>Feed Author</name></author></entry>
</feed>"""


def make_site(feeds: list[str], feed_extract: bool = False) -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "news",
            "name": "News",
            "base_url": "https://news.example.com",
            "feed_urls": feeds,
            "feed_extract": feed_extract,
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
        return CrawlState(url=url, site_slug="news")


class FakeQueue:
    def __init__(self) -> None:
        self.jobs: list[CrawlJob] = []

    async def put(self, job: CrawlJob, *, browser: bool = False) -> None:
        del browser
        self.jobs.append(job)


class TestFeedLinks:
    def test_rss_entries_are_extracted(self) -> None:
        assert feed_links(RSS_XML.encode()) == [
            "https://news.example.com/articles/rug",
            "https://news.example.com/articles/lamp",
            "https://news.example.com/articles/desk",
        ]

    def test_atom_entries_are_extracted(self) -> None:
        assert feed_links(ATOM_XML.encode()) == [
            "https://news.example.com/articles/rug"
        ]

    def test_rdf_entries_are_extracted(self) -> None:
        assert feed_links(RDF_XML.encode()) == [
            "https://news.example.com/articles/rug"
        ]

    def test_bozo_feed_still_yields_entries(self) -> None:
        links = feed_links(BOZO_XML.encode())
        assert "https://news.example.com/articles/rug" in links

    def test_garbage_yields_nothing(self) -> None:
        assert feed_links(b"not xml at all") == []


class TestFeedEntries:
    def test_rss_entries_carry_string_metadata(self) -> None:
        entries = feed_entries(META_RSS_XML.encode())
        assert entries["https://news.example.com/articles/rug"] == {
            "title": "Rug",
            "link": "https://news.example.com/articles/rug",
            "summary": "Summary for rug",
            "author": "editor@news.example.com (Editor)",
            "published": "Wed, 10 Dec 2026 10:00:00 +0200",
            "id": "rug-123",
        }

    def test_atom_entries_carry_metadata(self) -> None:
        entries = feed_entries(META_ATOM_XML.encode())
        assert entries["https://news.example.com/articles/lamp"] == {
            "title": "Lamp",
            "link": "https://news.example.com/articles/lamp",
            "published": "2026-12-10T08:00:00Z",
            "updated": "2026-12-11T08:00:00Z",
            "summary": "Summary for lamp",
            "author": "Feed Author",
        }

    def test_missing_optional_fields_are_absent(self) -> None:
        """Absent metadata is a missing key, never None — CrawlJob's strict
        dict[str, str] would reject None at enqueue time."""
        entries = feed_entries(META_RSS_XML.encode())
        bare = entries["https://news.example.com/articles/bare"]
        assert bare == {
            "title": "Bare",
            "link": "https://news.example.com/articles/bare",
        }
        assert all(isinstance(v, str) and v for v in bare.values())

    def test_non_crawlable_links_are_dropped(self) -> None:
        xml = (
            '<?xml version="1.0"?><rss version="2.0"><channel><title>N</title>'
            "<item><title>M</title><link>mailto:editor@news.example.com</link></item>"
            "<item><title>L</title></item>"
            "</channel></rss>"
        )
        assert feed_entries(xml.encode()) == {}

    def test_duplicate_cleaned_link_first_wins(self) -> None:
        xml = (
            '<?xml version="1.0"?><rss version="2.0"><channel><title>N</title>'
            "<item><title>First</title>"
            "<link>https://news.example.com/a/1?utm_source=x</link></item>"
            "<item><title>Second</title>"
            "<link>https://news.example.com/a/1?utm_source=y</link></item>"
            "</channel></rss>"
        )
        entries = feed_entries(xml.encode())
        assert entries["https://news.example.com/a/1"]["title"] == "First"


class TestCleanFeedLink:
    def test_non_http_schemes_are_dropped(self) -> None:
        assert clean_feed_link("mailto:editor@news.example.com") is None
        assert clean_feed_link("ftp://news.example.com/file") is None

    def test_fragment_is_stripped(self) -> None:
        assert (
            clean_feed_link("https://news.example.com/a/1#top")
            == "https://news.example.com/a/1"
        )

    def test_tracking_params_are_stripped(self) -> None:
        assert (
            clean_feed_link("https://news.example.com/a/1?utm_source=x&ocid=y")
            == "https://news.example.com/a/1"
        )

    def test_non_tracking_params_are_kept(self) -> None:
        assert (
            clean_feed_link("https://news.example.com/a/1?page=2&ref=story")
            == "https://news.example.com/a/1?page=2&ref=story"
        )


class TestFeedIngestion:
    async def test_expands_feed_and_enqueues_articles(self) -> None:
        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=RSS_XML)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                enqueued = await ingestion.seed(
                    make_site(["https://news.example.com/feed.xml"])
                )

        assert enqueued == 3
        assert {job.url for job in queue.jobs} == {
            "https://news.example.com/articles/rug",
            "https://news.example.com/articles/lamp",
            "https://news.example.com/articles/desk",
        }
        assert all(job.kind == "discover" for job in queue.jobs)

    async def test_off_site_and_noise_links_are_not_enqueued(self) -> None:
        """Sister/foreign hosts, non-http schemes, and tracking-noise
        duplicates must never become jobs."""
        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=MIXED_XML)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                enqueued = await ingestion.seed(
                    make_site(["https://news.example.com/feed.xml"])
                )

        assert enqueued == 1
        assert [job.url for job in queue.jobs] == [
            "https://news.example.com/articles/rug"
        ]

    async def test_known_urls_are_not_reenqueued(self) -> None:
        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=RSS_XML)
            )
            async with httpx.AsyncClient() as client:
                storage = FakeStorage({"https://news.example.com/articles/rug"})
                queue = FakeQueue()
                ingestion = FeedIngestion(client, storage, queue)
                enqueued = await ingestion.seed(
                    make_site(["https://news.example.com/feed.xml"])
                )
        assert enqueued == 2
        assert [job.url for job in queue.jobs] == [
            "https://news.example.com/articles/lamp",
            "https://news.example.com/articles/desk",
        ]

    async def test_no_feed_declared_is_a_noop(self) -> None:
        async with httpx.AsyncClient() as client:
            ingestion = FeedIngestion(client, FakeStorage(set()), FakeQueue())
            assert await ingestion.seed(make_site([])) == 0

    async def test_fetch_failure_yields_nothing(self) -> None:
        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(
                return_value=httpx.Response(500)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                assert await ingestion.seed(
                    make_site(["https://news.example.com/feed.xml"])
                ) == 0
        assert queue.jobs == []

    async def test_one_failing_feed_does_not_fail_the_others(self) -> None:
        with respx.mock as router:
            router.get("https://news.example.com/dead.xml").mock(
                return_value=httpx.Response(404)
            )
            router.get("https://news.example.com/live.xml").mock(
                return_value=httpx.Response(200, text=RSS_XML)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                enqueued = await ingestion.seed(
                    make_site(
                        [
                            "https://news.example.com/dead.xml",
                            "https://news.example.com/live.xml",
                        ]
                    )
                )
        assert enqueued == 3

    async def test_expansion_is_cached_for_the_day(self) -> None:
        """Second call within the TTL must not re-fetch the feed."""
        requests = 0

        def handler(request):
            nonlocal requests
            requests += 1
            return httpx.Response(200, text=RSS_XML)

        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(side_effect=handler)
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                site = make_site(["https://news.example.com/feed.xml"])
                await ingestion.seed(site)
                await ingestion.seed(site)
        assert requests == 1

    async def test_enqueue_cap_respects_limit(self) -> None:
        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=RSS_XML)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                enqueued = await ingestion.seed(
                    make_site(["https://news.example.com/feed.xml"]), limit=2
                )
        assert enqueued == 2

    async def test_feed_extract_seed_attaches_entry_metadata(self) -> None:
        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=META_RSS_XML)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                enqueued = await ingestion.seed(
                    make_site(["https://news.example.com/feed.xml"], feed_extract=True)
                )
        assert enqueued == 2
        rug = next(job for job in queue.jobs if job.url.endswith("/rug"))
        assert rug.document_meta == {
            "title": "Rug",
            "link": "https://news.example.com/articles/rug",
            "summary": "Summary for rug",
            "author": "editor@news.example.com (Editor)",
            "published": "Wed, 10 Dec 2026 10:00:00 +0200",
            "id": "rug-123",
        }

    async def test_discovery_seed_attaches_no_entry(self) -> None:
        with respx.mock as router:
            router.get("https://news.example.com/feed.xml").mock(
                return_value=httpx.Response(200, text=META_RSS_XML)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = FeedIngestion(client, FakeStorage(set()), queue)
                await ingestion.seed(
                    make_site(["https://news.example.com/feed.xml"])
                )
        assert all(job.document_meta is None for job in queue.jobs)
