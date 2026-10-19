"""Snapshot tests: parsed output is frozen per fixture page.

A snapshot diff means an intentional config change or an engine regression —
never a silent drift. Snapshots capture payloads AND field provenance.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from spiderforge.contracts.models import SiteConfig
from spiderforge.extraction import ExtractionEngine

FIXTURES = Path(__file__).parent.parent / "fixtures" / "html"


def blog_config() -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "snap-blog",
            "name": "Snap Blog",
            "base_url": "https://snap.example.com",
            "urls": ["https://snap.example.com/a"],
            "fields": [
                {
                    "name": "title",
                    "type": "str",
                    "required": True,
                    "is_business_key": True,
                    "strategies": [
                        {
                            "kind": "jsonld",
                            "selector": "graph[?type=='Article'].headline | [0]",
                        },
                        {"kind": "css", "selector": "article h1"},
                    ],
                },
                {
                    "name": "published_at",
                    "type": "datetime",
                    "required": True,
                    "strategies": [
                        {
                            "kind": "jsonld",
                            "selector": "graph[?type=='Article'].datePublished | [0]",
                        },
                        {
                            "kind": "attribute",
                            "selector": "time",
                            "attribute": "datetime",
                        },
                    ],
                },
                {
                    "name": "author",
                    "type": "str",
                    "required": False,
                    "default": "",
                    "strategies": [
                        {
                            "kind": "jsonld",
                            "selector": "graph[?type=='Article'].author | [0]",
                        },
                        {"kind": "css", "selector": ".byline"},
                    ],
                },
                {
                    "name": "body",
                    "type": "str",
                    "required": True,
                    "strategies": [{"kind": "css", "selector": "article .content"}],
                },
            ],
        }
    )


def product_config() -> SiteConfig:
    return SiteConfig.model_validate(
        {
            "slug": "snap-shop",
            "name": "Snap Shop",
            "base_url": "https://snap.example.com",
            "urls": ["https://snap.example.com/catalog"],
            "items": {"kind": "css", "selector": ".product"},
            "fields": [
                {
                    "name": "name",
                    "type": "str",
                    "required": True,
                    "strategies": [{"kind": "css", "selector": ".name"}],
                },
                {
                    "name": "price",
                    "type": "price_cents",
                    "required": True,
                    "strategies": [{"kind": "css", "selector": ".price"}],
                },
                {
                    "name": "id",
                    "type": "str",
                    "required": True,
                    "is_business_key": True,
                    "strategies": [{"kind": "attribute", "selector": "data-id"}],
                },
            ],
        }
    )


def _snapshotable(result) -> list[dict]:
    return [
        {
            "payload": {k: str(v) for k, v in item.payload.items()},
            "field_sources": dict(item.field_sources),
        }
        for item in result.items
    ]


@pytest.mark.parametrize(
    "fixture_name,config_factory",
    [
        ("blog_article.html", blog_config),
        ("product_list.html", product_config),
        ("broken_page.html", blog_config),
    ],
)
async def test_extraction_snapshot(snapshot, fixture_name, config_factory) -> None:
    engine = ExtractionEngine()
    html = (FIXTURES / fixture_name).read_bytes()
    result = await engine.extract(html, config_factory())
    assert _snapshotable(result) == snapshot
