# Spiderforge

Production-grade self-healing web scraper. Built to survive website changes:
dynamic selector strategies (no hardcoded selectors), strict data contracts,
intelligent rate limiting, incremental crawling, quarantine-gated validation,
and full observability — with a single in-process worker by default and
Redis-backed distributed mode when you outgrow it.

## Quickstart

```bash
# 1. Install uv and Python 3.12 (system Python is never touched)
curl -LsSf https://astral.sh/uv/install.sh | sh
uv python install 3.12

# 2. Install dependencies and Playwright chromium
uv sync
uv run playwright install chromium   # add --with-deps on fresh hosts

# 3. Start infrastructure (postgres, redis, prometheus, grafana)
docker compose -f deploy/docker-compose.yml up -d postgres redis prometheus grafana

# 4. Validate site configs
uv run spiderforge validate-config

# 5. Run the worker (arrives in Phase 2)
uv run spiderforge run-worker
```

## Design principles

- **Configuration-driven**: adding a new site is adding one YAML file in
  `configs/sites/`. Core code never changes for a new site; exotic sites get
  a parser plugin.
- **Dynamic selectors**: every field declares an ordered fallback chain of
  strategies — JSON-LD → microdata → stable attributes → CSS/XPath → regex.
  Selector health is tracked; unhealthy selectors auto-degrade to fallbacks
  and alert humans.
- **Strict contracts**: every boundary exchanges Pydantic models with
  `extra="forbid"`. A schema typo fails loudly, never silently.
- **Polite by construction**: per-domain token buckets, AIMD concurrency
  limits, Retry-After-aware backoff, circuit breakers. No proxy abstraction.
- **Incremental**: etag/last-modified conditional requests and content-hash
  skip — unchanged pages cost almost nothing.
- **Never retry blindly**: only 429/500/502/503/timeouts are retried.
  404/403 mark the URL dead; validation failures go to quarantine, never back
  into the queue.
- **No silent failures**: selector health, drift fingerprints, fill rates,
  and quarantine rates are metrics with alert rules. Bad data never reaches
  storage without a human being paged.

## Layout

```
configs/sites/    one YAML per site (git-versioned, schema-validated)
src/spiderforge/
  contracts/      strict Pydantic models + typed exceptions
  ports/          Protocol seams between components
  config/         settings, loader, hot-reload registry
  http/           transport: fetcher, rate limiters, retry, circuit breaker
  browser/        Playwright pool for JS-heavy sites
  extraction/     selector strategy engine, health, shadow mode, plugins
  validation/     contract validation, dedupe, anomalies, drift, quarantine
  pipeline/       per-URL state machine + scheduler
  queue/          in-process backend (default) and Redis/arq backend
  storage/        SQLAlchemy async repositories + Alembic
  monitoring/     structlog JSON, Prometheus, OpenTelemetry
deploy/           docker-compose, prometheus/alertmanager/grafana/ELK configs
docs/             architecture, onboarding, site-config guide, scaling
tests/            unit / integration / snapshots
```

See `docs/architecture.md` for the full picture.

## The litmus suite

```bash
uv run python scripts/litmus.py
```

Runs the six acceptance criteria against the real stack (fixture target +
Postgres + Redis): (a) new site via one YAML, zero core changes; (b) scale
harness; (c) website-change detection + shadow-mode promotion; (d) >=90%
coverage on extraction/validation; (e) recovery from storage outages and
503 storms; (f) onboarding material. Distributed-mode scaling:

```bash
SPIDERFORGE_QUEUE_BACKEND=arq uv run spiderforge run-scheduler &
SPIDERFORGE_QUEUE_BACKEND=arq uv run spiderforge run-worker &
SPIDERFORGE_QUEUE_BACKEND=arq uv run spiderforge run-worker &
```

See `docs/scaling.md` for the 100 → 1M URLs/day runbook.
