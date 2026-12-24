# Distributed deployment — operations reference (issue #79)

The two-node deployment (Acer control + Dell worker) is grounded in this
document's audits: the exact Postgres grants, the exact Redis ACL, the job
expiry policy, and the empirically pinned arq 0.28 behaviors.

## Pinned arq 0.28 behaviors (verified against this repo's pinned version)

These are proven by `tests/integration/test_distributed_lifecycle.py` — read
that file for the evidence; this is the contract:

1. **Enqueue is atomic and dedupes by job id**: WATCH on the job key +
   `EXISTS(job_key OR result_key)` + MULTI zadd. A deterministic job id
   (`sha256({site,url,kind})[:32]`) makes duplicate enqueues — simultaneous,
   while-queued, and while-processing — structurally impossible.
2. **A claimed job REMAINS in the queue zset until finish**; the claim is
   guarded by an in-progress key with TTL `job_timeout + 10s`, so a healthy
   job can never be executed twice.
3. **Completion deletes the job key** — a legitimate refresh re-enqueues
   immediately. **Result keys are NOT retained** (`keep_result=0`): spiderforge
   never reads them, and a retained result key would suppress legitimate
   re-crawls for an hour (the enqueue dedupe checks it).
4. **A hard-killed job is finalized as FAILED, not retried**: every claim
   INCRs the retry key, so the re-claim after the in-progress TTL exceeds
   `max_tries=1` and finishes the job without executing it. This is the
   duplicate-prevention guarantee. **Recovery is scheduler-driven**: the
   URL's crawl_state is untouched (state commits only with records), the next
   tick re-seeds the same deterministic id, and it executes exactly once.
5. **Known edge (xfail-pinned)**: under the suite's exact interleaving, the
   SAME worker's re-claim of a re-enqueued id can stall behind a lingering
   in-progress key (isolated replays pass at concurrency ≥ 2). The design
   does not rely on it: the scheduler re-seed is the guaranteed path, and a
   worker restart clears the state. **Worker concurrency is floored at 2**
   (`build_arq_worker`) — with `max_jobs=1` the slot bookkeeping drops the
   re-claim of a nack'd job entirely (pinned).

## Job expiry policy

- Enqueue sets `_expires = 7 days` explicitly (arq's default is 24h — a
  silent loss path for long backlogs).
- `spiderforge_queue_oldest_job_age_seconds` is gauged by the scheduler every
  tick; alert if it approaches the expiry window.
- **Expired jobs are always recreatable**: the scheduler re-seeds due rows
  every tick from crawl_state and discover seeds whenever `get_state is
  None`. Expiry can never permanently strand a URL.

## Phase 2 artifact A — Postgres grants for the `spiderforge_dell` role

Audited from the worker's actual queries (`storage/repository.py`,
`pipeline/*`). The worker performs DML only; DDL stays on the Acer.

```sql
CREATE ROLE spiderforge_dell LOGIN PASSWORD '<generated>';
GRANT CONNECT ON DATABASE spiderforge TO spiderforge_dell;
GRANT USAGE ON SCHEMA public TO spiderforge_dell;
-- Worker DML surface (tables in spiderforge schema):
GRANT SELECT, INSERT, UPDATE, DELETE ON crawl_state      TO spiderforge_dell;
GRANT SELECT, INSERT          ON records                TO spiderforge_dell;
GRANT SELECT, INSERT          ON raw_pages              TO spiderforge_dell;
GRANT SELECT, DELETE          ON raw_pages              TO spiderforge_dell; -- retention cleanup
GRANT SELECT, INSERT, UPDATE  ON quarantine             TO spiderforge_dell;
GRANT SELECT, INSERT, UPDATE  ON selector_health        TO spiderforge_dell;
GRANT SELECT, INSERT, UPDATE  ON site_meta              TO spiderforge_dell;
GRANT SELECT, INSERT          ON ingestion_outbox       TO spiderforge_dell; -- arachne trigger (invoker rights!)
-- Sequences (id columns — verified against information_schema during the
-- Phase 2 deploy; site_meta has no serial, quarantine's was missing from
-- the first audit pass):
GRANT USAGE, SELECT ON SEQUENCE raw_pages_id_seq        TO spiderforge_dell;
GRANT USAGE, SELECT ON SEQUENCE records_id_seq          TO spiderforge_dell;
GRANT USAGE, SELECT ON SEQUENCE selector_health_id_seq  TO spiderforge_dell;
GRANT USAGE, SELECT ON SEQUENCE quarantine_id_seq       TO spiderforge_dell;
```

Notes:
- **`ingestion_outbox` is required**: arachne's AFTER INSERT trigger on
  `raw_pages` runs with the INVOKER's privileges — the Dell's inserts go
  through it, so the role must hold INSERT on the outbox table.
- No EXECUTE on functions is granted (the worker calls none).
- `pg_hba.conf`: the two `host` lines are **user-scoped to
  `spiderforge_dell`** (Dell IP + loopback, scram-sha-256) and sit ABOVE the
  existing trust lines so they take effect; every other user keeps
  first-match trust unchanged. hostssl only if TLS is configured and
  verified on both machines — a private LAN does not encrypt traffic; the
  gap is documented here.
- `listen_addresses` lives in postgresql.conf as
  `'127.0.0.1,192.168.8.125'` — repeated `-h` flags on the systemd unit are
  last-wins on this build, so the conf value is the source of truth.

## Phase 2 artifact B — Redis ACL for the `spiderforge` user

Audited from arq 0.28's actual command usage (grep of the installed package:
get/set/setex/psetex/incr, zadd/zcard/zrem/zscore/zincrby/zrange/
zrangebyscore/zremrangebyscore, del/exists/expire/pexpire, watch/multi/exec)
plus RedisBucket's EVAL and the queue-age gauge's zrange — **corrected by
the Phase 2 gate run, which is the proof**:

```
ACL SETUSER spiderforge on ><generated> ~arq:* ~rl:* \
    +@sortedset +@string +@keyspace +@transaction +@scripting \
    +ping +select +info \
    -@admin -flushall -flushdb -keys -migrate -move -rename -renamenx \
    -restore -swapdb -failover -sync -psync
```

- `+ping`, `+select`, `+info` are empirically required by arq 0.28's pool
  creation: `create_pool` pings on connect, redis-py sends SELECT for a
  non-zero db, and `log_redis_info` pipelines INFO Server/Memory/Clients.
  The first grep-based pass missed all three (the worker crash-loops
  without them).
- **Deny beats allow in Redis ACL**, so `-@dangerous` would also deny INFO;
  the dangerous set is denied explicitly instead. FLUSHDB stays denied —
  the test fixtures clean via SCAN+DEL instead (SCAN is ACL-scoped and
  returns only keys the user may see).
- No admin commands; no other key patterns. The Dell cannot touch anything
  but the queue and limiter keys.
- Bind: `127.0.0.1 192.168.8.125`; the password lives in a 0600
  EnvironmentFile read by systemd, never in the repo or unit files.
  `SPIDERFORGE_REDIS_URL=redis://spiderforge:<pass>@192.168.8.125:6379/0`.
- Validate against the integration suite after applying (Phase 2 gate):
  `SPIDERFORGE_TEST_REDIS_URL=redis://spiderforge:<pass>@192.168.8.125:6379/15
  uv run pytest tests/integration/test_distributed*.py
  -p no:unraisableexception` — db 15, and the fixtures' cleanup is
  ACL-permitted. The flag disables pytest 9's unraisable-exception
  collection: under the suite's synthetic 20-way enqueue contention,
  redis-py abandons WatchError connections untracked and the session loop's
  GC surfaces them as third-party noise (every assertion passes; the dedupe
  result is unaffected). Gate run of 2026-12-24: green, 2 expected xfails.

## Deployment consistency

- Both machines run the SAME pinned git sha and `uv sync --frozen` lockfile.
- Each worker's startup banner and `spiderforge_build_info{sha,worker}`
  expose the deployed version; `SPIDERFORGE_EXPECTED_SHA` makes a worker
  refuse to start on a mismatch.
- Configs reach the Dell via the deploy step (rsync at the pinned sha +
  controlled unit restart), not blind hourly sync. The Dell never expands
  onedayonly URLs, so runtime divergence of that generated file is harmless.
- Metrics: the worker serves `/metrics` on `SPIDERFORGE_METRICS_PORT`
  (8001); the scheduler-only process serves its own (the queue-age gauge)
  on `SPIDERFORGE_SCHEDULER_METRICS_PORT` (8002). Both honor
  `SPIDERFORGE_METRICS_HOST`.

## Rate limiting: two separate controls

- **The global Redis token bucket** (per domain, atomic Lua) protects the
  SITES from excessive aggregate request rates — one budget across all
  workers. Distributed mode is **fail-closed**: a coordination failure
  defers the job (`RateLimitCoordinationError` → nack + metric), never
  fetches under a weakened budget. Local fallback exists ONLY in standalone
  memory mode.
- **Per-process AIMD** controls each worker's own concurrency aggressiveness
  (error ratio + p99). It is deliberately per-worker: total concurrency is
  the sum of per-machine capacities. One does not replace the other.
