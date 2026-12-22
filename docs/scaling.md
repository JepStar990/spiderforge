# Scaling: 100 URLs/day → 1M URLs/day

1M URLs/day ≈ 12 req/s sustained. Measured on a 1 vCPU / 1.8 GiB dev box,
the default single process sustains **16 req/s** end to end
(fetch → extract → validate → store, postgres included) — the 1M/day
throughput is already reachable in memory mode on modest hardware; the
levers below are for headroom, bursts, and redundancy.

## The levers (config + deployment only — no code changes)

| Lever | Where | Effect |
|---|---|---|
| Site rate limits | `rate_limit.bucket.rate/burst` per site YAML | allows the target's polite ceiling |
| Worker concurrency | `SPIDERFORGE_WORKER_CONCURRENCY` | parallel jobs per process |
| Queue backend | `SPIDERFORGE_QUEUE_BACKEND=arq` | distributed workers |
| Worker count | N × `spiderforge run-worker` processes | horizontal scale |
| DB | same Postgres; batch flush already at insertmanyvalues | 12 req/s is trivial; 10M/day wants a bigger instance |

## Real-world throughput: why live crawls are far slower

The harness numbers above are the pipeline's ceiling against a localhost
fixture with a 100 req/s bucket and millisecond responses. A polite live
crawl is deliberately capped in two layers, and either one shows up as
throughput far below the harness:

1. **Token bucket** — `rate_limit.bucket.rate` is the hard per-domain
   ceiling. A site configured for 2 req/s can never do more than ~2 urls/s.
2. **AIMD concurrency** — every `window_requests` (20) outcomes, the
   limiter compares the window's p99 latency against
   `aimd.latency_p99_ms` (default 3000ms) and the error ratio against
   `aimd.error_ratio_threshold`. Either trigger halves the concurrency
   (never below 1); a clean window adds `additive_step` (never above
   `max_concurrency`).

Steady-state throughput is roughly:

```
urls/s ≈ min(bucket.rate, AIMD capacity / page latency)
```

A slow target with ~2s pages pins AIMD at 1 concurrent job even though
the bucket allows 2 req/s — that is the observed ~0.5 req/s on a 343-page
live crawl, and it is the system working as designed (polite and
self-throttling), not a bug.

## Mapping symptoms to levers

| Symptom | Lever | Effect |
|---|---|---|
| Flat at exactly the bucket rate | `rate_limit.bucket.rate` / `burst` | raise only with the site's permission |
| Flat far below the bucket rate; `spiderforge_aimd_capacity` is 1 | `aimd.latency_p99_ms` | slow-but-stable pages otherwise keep halving capacity; raising lets concurrency grow |
| Capacity grows but never reaches your target | `aimd.max_concurrency` | the AIMD ceiling (default 10) |
| Capacity flips rapidly around slow pages | `aimd.window_requests` | more outcomes per decision = steadier; fewer = more reactive |
| Target healthy, bucket high, capacity at max — still slow | `SPIDERFORGE_WORKER_CONCURRENCY` | more parallel jobs per process |

Watch `spiderforge_aimd_capacity`, `spiderforge_token_bucket_wait_seconds`,
and `spiderforge_fetch_duration_seconds` in Grafana: the limiter metrics
say exactly which lever binds.

## Distributed mode

```bash
export SPIDERFORGE_QUEUE_BACKEND=arq
export SPIDERFORGE_REDIS_URL=redis://redis-host:6379/0

spiderforge run-scheduler &                    # EXACTLY ONE scheduler
SPIDERFORGE_SCHEDULER_ENABLED=false spiderforge run-worker &   # N consumers
SPIDERFORGE_SCHEDULER_ENABLED=false spiderforge run-worker &
```

- **`run-worker` embeds a scheduler by default** — worker-only machines MUST
  set `SPIDERFORGE_SCHEDULER_ENABLED=false`, or every machine re-seeds the
  world each tick. (This recipe supersedes the older one above it.)
- Two queues: `arq:crawl` (static/feed) and `arq:crawl:browser` (requires_js,
  routed at enqueue by site config). Browserless workers set
  `SPIDERFORGE_BROWSER_ENABLED=false` and register only the static queue —
  browser jobs structurally never reach them.
- **Deterministic job ids** (`sha256({site,url,kind})[:32]`) make arq's
  atomic enqueue a full dedupe: no duplicates from N schedulers, retries, or
  simultaneous enqueues. Worker concurrency is floored at 2 (pinned arq
  0.28 edge: max_jobs=1 drops nack'd re-claims).
- **Rate limits stay global**: one Redis-coordinated token bucket per
  domain (atomic Lua). AIMD and circuit breakers are per-worker — each
  worker adapts its own concurrency, the shared bucket enforces the
  polite rate. They are separate controls; one never replaces the other.
- **Redis outage is fail-closed in distributed mode**: jobs defer
  (`spiderforge_rate_limit_coordination_failures_total`) rather than fetch
  under a weakened budget. Local fallback exists only in standalone
  memory mode.
- arq's own retries are disabled (`max_tries=1`): spiderforge's retry
  policy owns retries — no double-retry.
- A hard-killed worker's job is finalized failed by the retry accounting
  (never double-executed); the scheduler re-seeds the due URL on the next
  tick — recovery is scheduler-driven. Full operations reference:
  `docs/distributed.md`.

## Measured results (this repo's load harness)

`uv run python scripts/load_test.py --urls N --backend memory|arq --workers K`

| Mode | Result (1 vCPU / 1.8 GiB dev box) |
|---|---|
| memory, 1 process, 4 concurrent jobs | 16.2 urls/s ≈ 1.4M urls/day |
| arq, 2 worker subprocesses | 9.8 urls/s (subprocess overhead on ONE core) |

The 1M/day number assumes the pipeline stays the bottleneck-free design it
is; on the production host (more cores), run the same harness — memory mode
with raised `SPIDERFORGE_WORKER_CONCURRENCY` first, then arq with 2-4
workers — and expect linear throughput per worker until Postgres or the
target's politeness ceiling binds.

## Verified scaling runbook (production host)

1. `SPIDERFORGE_WORKER_CONCURRENCY=16` memory mode → measure via
   `spiderforge_http_requests_total` rate in Grafana.
2. If flat, add workers: `SPIDERFORGE_QUEUE_BACKEND=arq`, 4 × run-worker.
3. Watch `spiderforge_aimd_capacity` and `spiderforge_token_bucket_wait_seconds`
   — the limiter will tell you which domain is the ceiling.
4. Postgres: at 100+ req/s sustained, raise `PG_MEM_LIMIT` and check
   `spiderforge_queue_size` — the queue metric is the backpressure signal.
