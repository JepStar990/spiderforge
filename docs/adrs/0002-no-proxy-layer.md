# ADR 0002 — Direct transport, no proxy abstraction

- Status: superseded by [ADR 0004](0004-proxy-transport.md)
- Date: 2026-10-19

> Historical note: this decision held while the product requirement was
> "no proxies". ADR 0004 revisits it — direct connections remain the
> default, and proxies are now an opt-in per site.

## Context

Rotating-proxy layers are a common scraper "solution" that gets cheap
datacenter IPs blocked fast and adds latency, cost, and failure modes.
The product requirement was explicit: no proxy abstraction.

## Decision

1. Direct connections only: httpx with HTTP/2 for static pages, real
   chromium (Playwright) for JS pages.
2. Politeness is the blocking defense: per-domain token buckets, AIMD
   concurrency limits, Retry-After-aware backoff, circuit breakers.
3. The transport is a seam (`ports.Fetcher`): if a future product decision
   requires proxies, it lands as a new Fetcher implementation — no
   rewrite. The decision is reversible by design.

## Consequences

- Lower ops complexity; respectful behaviour keeps targets healthy.
- Risk accepted: IP-based blocking by aggressive targets is not mitigated
  here. TLS fingerprint realism (real chromium, http2) is the mitigation
  in use.
