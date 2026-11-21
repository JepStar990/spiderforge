# Onboarding — understand spiderforge in a few hours

Target: a new engineer who has never seen the codebase can bootstrap the
environment, add a site, run a crawl, and see records + dashboards, in
under a few hours. Follow this in order.

## Hour 1 — run it

```bash
# 1. Toolchain (system Python is never touched)
curl -LsSf https://astral.sh/uv/install.sh | sh
uv python install 3.12

# 2. Code + deps + browser
git clone <repo-url> spiderforge && cd spiderforge
uv sync
uv run playwright install chromium    # --with-deps on fresh hosts

# 3. Infrastructure
docker compose -f deploy/docker-compose.yml up -d postgres redis prometheus grafana alertmanager

# 4. Migrate + validate + run
uv run spiderforge migrate
uv run spiderforge validate-config
uv run spiderforge run-worker            # Ctrl-C to stop
```

Open Grafana at http://localhost:3000 (admin / spiderforge) → Spiderforge
Overview dashboard. Prometheus: http://localhost:9090.

## Hour 2 — add your first site

1. Copy `configs/sites/example_blog.yaml` → `configs/sites/<slug>.yaml`.
2. Point `urls` at real pages, write selectors per `docs/site-configs.md`
   (JSON-LD first — check View Source for `application/ld+json`).
3. `uv run spiderforge validate-config --config configs/sites/<slug>.yaml`
4. Restart the worker (or wait one registry-reload tick) — the scheduler
   seeds the URLs automatically. Records land in `records`, bad data in
   `quarantine`.

After deleting rows (or changing selectors) you may want an immediate
re-crawl instead of waiting for the crawl interval:

```bash
uv run spiderforge reset-crawl --site <slug> --yes
```

This clears the site's `crawl_state`, so the next scheduler tick seeds a
full re-crawl of every configured URL. Without `--yes` it prompts with
the number of URLs affected before clearing.

## Hour 3 — the architecture in one page

Read `docs/architecture.md` (the state machine diagram is the core).
Then read these files in order — they are short and self-documenting:

1. `src/spiderforge/contracts/models.py` — every model, strict.
2. `src/spiderforge/pipeline/worker.py` — the per-URL state machine.
3. `src/spiderforge/http/ratelimit.py` — bucket + AIMD + breaker.
4. `src/spiderforge/extraction/engine.py` — strategy chains.
5. `src/spiderforge/validation/validator.py` — the store/quarantine gate.

Run the tests: `uv run pytest` (unit + integration + snapshots; a local
fixture server and a test database are created automatically — Docker
must be running).

## Hour 4 — the litmus suite

```bash
uv run python scripts/litmus.py
```

Runs the six acceptance criteria end to end (new site without core changes,
scale harness, change detection, coverage gate, failure recovery, and this
onboarding doc). Then read `docs/scaling.md` for the 1M URLs/day runbook.

## Where things live (cheat sheet)

| Question | Where |
|---|---|
| "How do I add a site?" | one YAML in `configs/sites/` |
| "Why was this batch not stored?" | `quarantine` table + validation report |
| "Which selector produced this field?" | `records.field_sources` |
| "Did the site change?" | Grafana selector-failure panel, `SelectorUnhealthy` |
| "How do I re-crawl a site now?" | `spiderforge reset-crawl --site <slug> --yes` |
| "Why is a domain slow?" | AIMD capacity + token-bucket wait metrics |
| "How do we scale?" | `SPIDERFORGE_QUEUE_BACKEND=arq` + N workers (docs/scaling.md) |
