# ADR 0005 — Outbox-aware raw-page retention

- Status: accepted
- Date: 2026-12-24

## Context

Raw pages accumulate locally (~29 GB at 7 days of growth) while arachne
archives every page to Azure under never-delete. Retention
(`raw_retention_days`) was never enabled because the cleanup deleted
blindly by `fetched_at` — a page the uploader had not archived yet would
be destroyed, so arachne's startup guard refused to run alongside it
(issue #93).

## Decision

1. **Deletion is outbox-gated.** A raw page is deletable only when an
   `ingestion_outbox` row with status `COMMITTED` exists for it. That
   status means the blob is in Azure and read-back verified; arachne's
   enqueue guards never re-arm a page once any row is COMMITTED, so the
   archive holds the authoritative copy. FAILED/QUARANTINED/active rows
   keep their raw page — operator intervention stays possible.
2. **Paced in batches.** Each scheduler tick deletes at most
   `raw_retention_batch_size` (default 5000) rows. The initial ~250k-row
   purge drains in ~25 minutes of 30s ticks with short lock holds, so the
   live worker keeps inserting raw pages throughout.
3. **Never blind-delete.** When `ingestion_outbox` is missing or the role
   cannot read it (litmus/loadtest DBs, bare SQLite), retention logs
   `raw_retention_skip` and deletes nothing.
4. **Env contract with arachne.** Enabling retention requires
   `SPIDERFORGE_RAW_RETENTION_DAYS>0` alongside
   `SPIDERFORGE_RAW_RETENTION_MODE=outbox_aware` in the same unit
   (see arachne ADR-014).

## Consequences

- The scheduler and worker both construct the retention path; only the
  process whose unit sets the env vars actually deletes.
- Dead tuples are reused by new raw-page inserts; the table file does not
  shrink without an operator-chosen VACUUM FULL during a maintenance
  window.
- Litmus/loadtest suites exercise the warn-and-skip path, never the
  production delete.
