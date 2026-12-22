"""Sitemap ingestion: index recursion, dedupe, caching, failure modes."""

from __future__ import annotations

import gzip

import httpx
import respx

from spiderforge.contracts.models import CrawlJob, CrawlState, SiteConfig
from spiderforge.pipeline.sitemaps import SitemapIngestion, sitemap_text

INDEX_XML = """<?xml version="1.0"?>
<urlset><sitemapindex>
<loc>https://shop.example.com/sitemap_products_1.xml</loc>
<loc>https://shop.example.com/sitemap_pages_1.xml</loc>
</sitemapindex></urlset>"""

PRODUCTS_XML = """<?xml version="1.0"?>
<urlset>
<loc>https://shop.example.com/products/rug</loc>
<loc>https://shop.example.com/products/lamp</loc>
</urlset>"""

PAGES_XML = """<?xml version="1.0"?>
<urlset>
<loc>https://shop.example.com/about</loc>
</urlset>"""

# A sitemap whose locs point at a sister property - crawling those under
# this site's config would run the wrong selectors on foreign pages.
SISTER_XML = """<?xml version="1.0"?>
<urlset>
<loc>https://shop.example.com/products/rug</loc>
<loc>https://sister.example.com/products/bed</loc>
<loc>https://deals.shop.example.com/products/desk</loc>
<loc>https://shop.other.com/products/sofa</loc>
</urlset>"""


def make_site(sitemaps: list[str]) -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "shop",
            "name": "Shop",
            "base_url": "https://shop.example.com",
            "sitemap_urls": sitemaps,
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


class TestSitemapIngestion:
    async def test_expands_index_and_enqueues_products(self) -> None:
        with respx.mock as router:
            router.get("https://shop.example.com/sitemap.xml").mock(
                return_value=httpx.Response(200, text=INDEX_XML)
            )
            router.get("https://shop.example.com/sitemap_products_1.xml").mock(
                return_value=httpx.Response(200, text=PRODUCTS_XML)
            )
            router.get("https://shop.example.com/sitemap_pages_1.xml").mock(
                return_value=httpx.Response(200, text=PAGES_XML)
            )
            async with httpx.AsyncClient() as client:
                storage = FakeStorage(set())
                queue = FakeQueue()
                ingestion = SitemapIngestion(client, storage, queue)
                enqueued = await ingestion.seed(
                    make_site(["https://shop.example.com/sitemap.xml"])
                )

        assert enqueued == 3
        urls = {job.url for job in queue.jobs}
        assert urls == {
            "https://shop.example.com/products/rug",
            "https://shop.example.com/products/lamp",
            "https://shop.example.com/about",
        }
        assert all(job.kind == "discover" for job in queue.jobs)

    async def test_gzip_sitemap_files_are_expanded(self) -> None:
        """.xml.gz sitemaps are gzip payloads, not content-encoded responses —
        httpx leaves them compressed, so decompression is on us (takealot)."""
        with respx.mock as router:
            router.get("https://shop.example.com/sitemap.xml").mock(
                return_value=httpx.Response(200, content=gzip.compress(INDEX_XML.encode()))
            )
            router.get("https://shop.example.com/sitemap_products_1.xml").mock(
                return_value=httpx.Response(200, content=gzip.compress(PRODUCTS_XML.encode()))
            )
            router.get("https://shop.example.com/sitemap_pages_1.xml").mock(
                return_value=httpx.Response(200, content=gzip.compress(PAGES_XML.encode()))
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = SitemapIngestion(client, FakeStorage(set()), queue)
                enqueued = await ingestion.seed(
                    make_site(["https://shop.example.com/sitemap.xml"])
                )
        assert enqueued == 3
        assert {j.url for j in queue.jobs} == {
            "https://shop.example.com/products/rug",
            "https://shop.example.com/products/lamp",
            "https://shop.example.com/about",
        }

    def test_sitemap_text_decompresses_gzip_payloads(self) -> None:
        assert sitemap_text(gzip.compress(PRODUCTS_XML.encode())) == PRODUCTS_XML
        assert sitemap_text(b"plain xml") == "plain xml"

    async def test_known_urls_are_not_reenqueued(self) -> None:
        with respx.mock as router:
            router.get("https://shop.example.com/sitemap.xml").mock(
                return_value=httpx.Response(200, text=PRODUCTS_XML)
            )
            async with httpx.AsyncClient() as client:
                storage = FakeStorage({"https://shop.example.com/products/rug"})
                queue = FakeQueue()
                ingestion = SitemapIngestion(client, storage, queue)
                enqueued = await ingestion.seed(
                    make_site(["https://shop.example.com/sitemap.xml"])
                )
        assert enqueued == 1
        assert [j.url for j in queue.jobs] == ["https://shop.example.com/products/lamp"]

    async def test_no_sitemap_declared_is_a_noop(self) -> None:
        async with httpx.AsyncClient() as client:
            ingestion = SitemapIngestion(client, FakeStorage(set()), FakeQueue())
            assert await ingestion.seed(make_site([])) == 0

    async def test_off_site_locs_are_not_enqueued(self) -> None:
        """Sister-property and other-domain locs must never become jobs."""
        with respx.mock as router:
            router.get("https://shop.example.com/sitemap.xml").mock(
                return_value=httpx.Response(200, text=SISTER_XML)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = SitemapIngestion(client, FakeStorage(set()), queue)
                enqueued = await ingestion.seed(
                    make_site(["https://shop.example.com/sitemap.xml"])
                )

        # Same-domain locs and subdomains of the site survive; a sister
        # property (sister.example.com) and other domains do not.
        assert enqueued == 2
        assert {j.url for j in queue.jobs} == {
            "https://shop.example.com/products/rug",
            "https://deals.shop.example.com/products/desk",
        }

    async def test_fetch_failure_yields_nothing(self) -> None:
        with respx.mock as router:
            router.get("https://shop.example.com/sitemap.xml").mock(
                return_value=httpx.Response(500)
            )
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = SitemapIngestion(client, FakeStorage(set()), queue)
                assert await ingestion.seed(
                    make_site(["https://shop.example.com/sitemap.xml"])
                ) == 0
        assert queue.jobs == []

    async def test_expansion_is_cached_for_the_day(self) -> None:
        """Second call within the TTL must not re-fetch the sitemap."""
        requests = 0

        def handler(request):
            nonlocal requests
            requests += 1
            return httpx.Response(200, text=PRODUCTS_XML)

        with respx.mock as router:
            router.get("https://shop.example.com/sitemap.xml").mock(side_effect=handler)
            async with httpx.AsyncClient() as client:
                queue = FakeQueue()
                ingestion = SitemapIngestion(client, FakeStorage(set()), queue)
                site = make_site(["https://shop.example.com/sitemap.xml"])
                await ingestion.seed(site)
                await ingestion.seed(site)
        assert requests == 1
