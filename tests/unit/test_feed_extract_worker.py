"""Worker feed-extract branch: entry metadata is the whole document.

A job carrying document_meta must never touch the network: no robots check,
no rate limiter, no fetcher — the entry JSON goes straight to the
content stage as a synthetic FetchResult.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from spiderforge.config.registry import SiteRegistry
from spiderforge.contracts.models import CrawlJob, CrawlState, FetchResult
from spiderforge.pipeline.worker import CrawlWorker, synthetic_document_result

ENTRY = {
    "title": "Hello",
    "link": "https://news.example.com/articles/hello",
    "published": "Wed, 10 Dec 2026 10:00:00 +0200",
}

SITE_YAML = """
slug: news
name: News
base_url: https://news.example.com
urls:
  - https://news.example.com/articles/hello
fields:
  - {name: title, type: str, strategies: [{kind: css, selector: h1}]}
"""


def entry_hash(entry: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(entry, sort_keys=True).encode()).hexdigest()


class FakeStorage:
    def __init__(self, state: CrawlState | None = None) -> None:
        self.state = state
        self.upserts: list[CrawlState] = []

    async def get_state(self, url: str) -> CrawlState | None:
        return self.state

    async def upsert_state(self, state: CrawlState) -> None:
        self.upserts.append(state)


class FakeQueue:
    def __init__(self) -> None:
        self.acked: list[CrawlJob] = []

    async def ack(self, job: CrawlJob) -> None:
        self.acked.append(job)


class FakeLimiter:
    def __init__(self) -> None:
        self.acquires = 0

    async def acquire(self, domain: str) -> None:
        self.acquires += 1

    async def release(self, domain: str, ok: bool, status_code, latency_ms: float) -> None:
        pass


class FakeRobots:
    def __init__(self) -> None:
        self.checks = 0

    async def allowed(self, url: str, user_agent=None, proxy=None) -> bool:
        self.checks += 1
        return True


class BoomFetcher:
    async def fetch(self, request):
        raise AssertionError("fetcher must not be called for feed-extract jobs")


class OkFetcher:
    def __init__(self) -> None:
        self.calls = 0

    async def fetch(self, request):
        self.calls += 1
        return FetchResult(
            url=request.url, status_code=200, body=b"<html></html>", content_hash="abc"
        )


class SpyStage:
    def __init__(self) -> None:
        self.calls: list[FetchResult] = []

    async def __call__(self, result, config, state):
        self.calls.append(result)
        return state


def make_worker(tmp_path: Path, *, storage, fetcher, stage):
    (tmp_path / "news.yaml").write_text(SITE_YAML)
    return CrawlWorker(
        FakeQueue(),
        storage,
        FakeLimiter(),
        SiteRegistry(tmp_path),
        fetcher,
        FakeRobots(),
        content_stage=stage,
        concurrency=1,
    )


def test_synthetic_document_result_shape() -> None:
    job = CrawlJob(site_slug="news", url=ENTRY["link"], document_meta=ENTRY)
    result = synthetic_document_result(job)
    assert result.url == ENTRY["link"]
    assert result.status_code == 200
    assert result.headers == {"content-type": "application/json"}
    assert result.body == json.dumps(ENTRY, sort_keys=True).encode()
    assert result.content_hash == entry_hash(ENTRY)
    assert result.source.value == "network"


async def test_document_meta_job_never_touches_network(tmp_path) -> None:
    """The feed branch skips robots/limiter/fetcher entirely and feeds the
    entry JSON to the content stage, then acks."""
    robots = FakeRobots()
    limiter = FakeLimiter()
    queue = FakeQueue()
    stage = SpyStage()
    (tmp_path / "news.yaml").write_text(SITE_YAML)
    worker = CrawlWorker(
        queue,
        FakeStorage(),
        limiter,
        SiteRegistry(tmp_path),
        BoomFetcher(),
        robots,
        content_stage=stage,
        concurrency=1,
    )

    job = CrawlJob(site_slug="news", url=ENTRY["link"], document_meta=ENTRY)
    await worker.process(job)

    assert robots.checks == 0
    assert limiter.acquires == 0
    assert len(stage.calls) == 1
    assert stage.calls[0].url == ENTRY["link"]
    assert stage.calls[0].body == json.dumps(ENTRY, sort_keys=True).encode()
    assert stage.calls[0].content_hash == entry_hash(ENTRY)
    assert queue.acked == [job]


async def test_unchanged_entry_hash_skips_content_stage(tmp_path) -> None:
    """A refresh whose entry is unchanged must not re-extract."""
    state = CrawlState(
        url=ENTRY["link"], site_slug="news", content_hash=entry_hash(ENTRY)
    )
    stage = SpyStage()
    worker = make_worker(
        tmp_path, storage=FakeStorage(state), fetcher=BoomFetcher(), stage=stage
    )

    job = CrawlJob(site_slug="news", url=ENTRY["link"], document_meta=ENTRY)
    await worker.process(job)

    assert stage.calls == []
    assert worker._storage.upserts == [state]
    assert state.next_due_at is not None


async def test_job_without_document_meta_uses_fetcher(tmp_path) -> None:
    """The normal HTML/API path is untouched by the feed branch."""
    fetcher = OkFetcher()
    stage = SpyStage()
    worker = make_worker(
        tmp_path, storage=FakeStorage(), fetcher=fetcher, stage=stage
    )

    await worker.process(CrawlJob(site_slug="news", url=ENTRY["link"]))

    assert fetcher.calls == 1
    assert len(stage.calls) == 1
    assert stage.calls[0].body == b"<html></html>"
