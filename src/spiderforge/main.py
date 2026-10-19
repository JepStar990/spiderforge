"""Spiderforge CLI entry point.

Subcommands map to the product's operational verbs. Phase-gated commands
raise a clear "not implemented in this phase" error rather than failing
silently.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from spiderforge.config import Settings, load_all_sites, load_site_config
from spiderforge.contracts.errors import ConfigError, SpiderforgeError


def _fail(message: str) -> None:
    print(f"error: {message}", file=sys.stderr)
    raise SystemExit(1)


def cmd_validate_config(args: argparse.Namespace) -> None:
    if args.config:
        path = Path(args.config)
        config = load_site_config(path)
        print(f"OK   {path.name}: site {config.slug!r} v{config.version} "
              f"({len(config.fields)} fields, js={config.requires_js})")
        return

    settings = Settings(config_dir=args.config_dir) if args.config_dir else Settings()
    sites = load_all_sites(settings.resolved_config_dir)
    if not sites:
        _fail(f"no site configs found in {settings.resolved_config_dir}")
    for slug, config in sites.items():
        print(f"OK   {slug:<24} v{config.version}  {len(config.fields)} fields "
              f"{len(config.urls)} urls  js={config.requires_js}")


def cmd_run_worker(args: argparse.Namespace) -> None:
    _fail("run-worker: not implemented yet (arrives in Phase 2)")


def cmd_migrate(args: argparse.Namespace) -> None:
    _fail("migrate: not implemented yet (arrives in Phase 2)")


def cmd_shadow_run(args: argparse.Namespace) -> None:
    _fail("shadow-run: not implemented yet (arrives in Phase 4)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="spiderforge")
    parser.add_argument("--config-dir", help="site configs directory (default: configs/sites)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate-config", help="strictly validate site configs")
    p.add_argument("--config", help="validate a single site YAML file")
    p.set_defaults(func=cmd_validate_config)

    sub.add_parser("run-worker", help="run the crawl worker").set_defaults(func=cmd_run_worker)
    sub.add_parser("migrate", help="apply database migrations").set_defaults(func=cmd_migrate)
    shadow = sub.add_parser("shadow-run", help="run shadow-mode evaluation")
    shadow.set_defaults(func=cmd_shadow_run)
    return parser


def cli() -> None:
    parser = build_parser()
    args = parser.parse_args()
    try:
        args.func(args)
    except ConfigError as exc:
        _fail(str(exc))
    except SpiderforgeError as exc:
        _fail(str(exc))


if __name__ == "__main__":
    cli()
