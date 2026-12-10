# ADR 0004 — Pluggable proxy transport, no-proxy default

- Status: accepted
- Date: 2026-12-10

## Context

ADR 0002 deliberately excluded a proxy abstraction and accepted the risk
that aggressive targets would block datacenter IPs. Issue #9 asked to
revisit: for sites that block datacenter traffic, the crawler needs IP
rotation without rebuilding the transport.

## Decision

1. **No-proxy stays the default.** Direct connections remain the normal
   path — proxies are opt-in per site:
   `proxy: {urls: [...]}` routes every fetch for that site through the
   listed proxies in round-robin order.
2. **One transport for everything.** robots.txt is fetched through the
   same proxy as the site's pages — a datacenter-blocked origin must
   never be probed directly, not even for its rules file.
3. **Static transport:** one httpx client per distinct proxy URL
   (httpx attaches proxies per client), shared by all sites declaring
   that proxy; the main client serves the no-proxy path.
4. **Browser transport:** one Playwright context per distinct proxy URL
   (chromium attaches proxies per context), alongside the direct
   context. Login flows and page actions run inside the proxied
   context, so auth cookies and sessions stay transport-consistent.
5. **Politeness is transport-independent.** Token buckets, AIMD, the
   circuit breaker, and retries all key on the target domain, never on
   the proxy — a proxy changes who the site sees, not how politely it
   is crawled.

## Consequences

- Sites that block datacenter IPs can rotate through residential or
  datacenter proxies while the crawler stays respectful.
- Resource cost is bounded by the number of DISTINCT proxy URLs
  declared, not by the number of sites: one extra client and one extra
  browser context per proxy.
- Proxy URLs (with credentials) are plain config; operators should use
  low-privilege credentials and treat configs as secrets.
- Supersedes ADR 0002.
