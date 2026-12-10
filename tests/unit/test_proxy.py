"""Round-robin proxy selection for proxied sites."""

from __future__ import annotations

from spiderforge.contracts.models import SiteConfig
from spiderforge.pipeline.worker import pick_proxy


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


class TestPickProxy:
    def test_no_proxy_config_is_direct(self) -> None:
        site = make_site()
        assert pick_proxy(site, 0) == (None, 0)
        assert pick_proxy(site, 5) == (None, 5)

    def test_single_proxy_is_always_chosen(self) -> None:
        site = make_site(proxy={"urls": ["http://p1:8080"]})
        assert pick_proxy(site, 0) == ("http://p1:8080", 1)
        assert pick_proxy(site, 3) == ("http://p1:8080", 4)

    def test_round_robin_across_the_list(self) -> None:
        site = make_site(
            proxy={"urls": ["http://p1:8080", "http://p2:8080", "http://p3:8080"]}
        )
        picks = [pick_proxy(site, cursor)[0] for cursor in range(5)]
        assert picks == [
            "http://p1:8080",
            "http://p2:8080",
            "http://p3:8080",
            "http://p1:8080",
            "http://p2:8080",
        ]
        # Cursors advance monotonically so rotation never stalls.
        assert pick_proxy(site, 9) == ("http://p1:8080", 10)
