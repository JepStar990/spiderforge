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

## Distributed mode

```bash
export SPIDERFORGE_QUEUE_BACKEND=arq
export SPIDERFORGE_REDIS_URL=redis://redis-host:6379/0

spiderforge run-scheduler &                    # one scheduler
spiderforge run-worker &                       # N workers (each: own AIMD+breaker)
spiderforge run-worker &
```

- The queue is a Redis zset; every worker pulls jobs.
- **Rate limits stay global**: one Redis-coordinated token bucket per
  domain (atomic Lua). AIMD and circuit breakers are per-worker — each
  worker adapts its own concurrency, the shared bucket enforces the
  polite rate.
- Redis outage: buckets fall back to local + alert; workers keep running.
- arq's own retries are disabled (`max_tries=1`): spiderforge's retry
  policy owns retries — no double-retry.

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
