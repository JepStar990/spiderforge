# Architecture

Spiderforge is a config-driven, self-healing scraper. One principle runs
through every layer: **nothing fails silently**. Selectors degrade, alert,
and promote via shadow mode; bad data is quarantined, never stored; every
failure is metered, logged with a correlation id, and alertable.

## Layers (strict separation of concerns)

```
configs/sites/*.yaml        site declarations — no logic, git-versioned
       │
       ▼
config/                     Settings (env) · loader (strict) · hot-reload registry
contracts/                  ALL Pydantic models + typed errors (single source of truth)
ports/                      Protocol seams: queue, storage, limiter, fetcher, validator
       │
       ├── http/            transport: httpx client (HTTP/2, direct, no proxies),
       │                    fetcher (conditional GETs, 304, sha256), token bucket,
       │                    AIMD concurrency, circuit breaker, retry policy
       ├── browser/         Playwright pool (budgeted, deterministic) + JS fetcher
       ├── extraction/      engine (strategy chains), resolvers, transforms,
       │                    selector health, shadow runner, plugin registry
       ├── validation/      contract validator, dedupe, anomalies, drift,
       │                    quarantine gate
       ├── pipeline/        worker (per-URL state machine), scheduler, stages
       ├── queue/           memory (default) or arq/Redis (distributed)
       ├── storage/         SQLAlchemy async repositories (Postgres + SQLite),
       │                    alembic migrations (Postgres)
       └── monitoring/      structlog JSON, prometheus, OTel, metrics server
```

## The per-URL state machine

```
                  ┌──────────────┐
        enqueue ─▶│ fetch (+selective retries) │
                  └──────┬───────┘
                         │ 304? ───────────────▶ done (zero bytes)
                         │ hash unchanged? ────▶ done (no re-parse)
                         ▼
                  ┌──────────────┐
                  │ extract      │ selector chains, health, shadow eval
                  └──────┬───────┘
                         ▼
                  ┌──────────────┐   fail ──▶ QUARANTINE + alert (never retried)
                  │ validate     │
                  └──────┬───────┘   ok ────▶ STORE (records + state, one txn)
                         ▼
                  schedule next crawl (crawl_interval_seconds)
```

Retry contract: ONLY 429/500/502/503/timeouts are retried (Retry-After
honoured, exponential + jitter). 404/403 mark the URL DEAD. Validation
failures go to quarantine, never back into the queue. Storage outages
requeue the job with backoff — no job is ever dropped.

## Storage backends

Everything above the repository sees only the `StorageRepository`
protocol — the backend is chosen by the `SPIDERFORGE_DATABASE_URL`
scheme:

- **Postgres** (`postgresql+asyncpg://`, the default): production
  backend, migrations via alembic, JSONB columns.
- **SQLite** (`sqlite+aiosqlite:///path.db`): one shared implementation,
  schema created on startup (no migrations). For tests, one-box smoke
  crawls, and small deployments — a full pipeline run needs nothing but
  the database file. Numeric-stat deviation is computed in Python here
  (SQLite has no `stddev`); everything else is portable SQL.

The litmus suite proves both: check (a) runs the one-site smoke on
Postgres, check (g) runs the same crawl on SQLite with no Postgres
running.

## Rate limiting (politeness core)

- **Token bucket** per domain: hard sustained rate + burst. Local in
  single-worker mode; one Redis-coordinated bucket (atomic Lua) shared by
  all workers in distributed mode. Redis outage → local fallback + alert.
- **AIMD concurrency** per domain (per worker): additive increase,
  multiplicative decrease on error ratio or p99 latency. Never below 1.
- **Circuit breaker** per domain: sustained 5xx/timeouts open the circuit
  (fail fast, no requests); 429 never breaks it — rate limiting is expected
  behaviour, not breakage. Half-open probes allow recovery.

## Anti-breakage (why the scraper keeps working)

1. **Stable-first selectors.** Every field declares an ordered chain:
   JSON-LD → microdata → stable attributes (data-*, itemprop) → CSS/XPath
   → regex → plugin. Positional selectors are discouraged in the config
   guide — they are the first thing to break.
2. **Selector health.** Every attempt is counted; 50 consecutive failures
   disable a strategy (cooldown), the chain auto-degrades to fallbacks,
   and Prometheus fires `SelectorUnhealthy`.
3. **Shadow mode.** Bumping a config's `version` activates the new config
   in shadow: one fetch, two parses, storage always from the active config.
   After 10 clean shadow batches the shadow auto-promotes; a losing shadow
   never ships.
4. **Drift detection.** The schema fingerprint (fields × strategies) is
   stored per site. A fingerprint change without a version bump fires
   `SchemaDriftDetected` — edited outside the protocol.
5. **Quarantine gate.** Missing required fields, numeric anomalies, and
   duplicate hashes are all visible in the validation report; batches that
   fail the gate are quarantined with the full report, never stored.

## Incremental crawling

Per-URL state stores `etag`, `last_modified`, `content_hash`, `updated_at`.
Conditional GETs turn unchanged pages into 304s (zero body transfer); the
content hash skips re-parsing when validators are absent. JS sites cannot
send conditional headers from a browser — they rely on the hash skip.

## Scaling model

The default is ONE process: asyncio worker + scheduler + memory queue.
Scaling is architectural, not a rewrite:

- `SPIDERFORGE_QUEUE_BACKEND=arq` switches the queue to Redis.
- Run N `spiderforge run-worker` processes (each with its own AIMD +
  breaker) + one `spiderforge run-scheduler`. The Redis bucket keeps the
  per-domain rate global.
- Raise `rate_limit` values and `worker_concurrency` per site config.

See `docs/scaling.md` for the 100 → 1M URLs/day math and runbook.
