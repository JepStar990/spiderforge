# Site Config Guide

Adding a new site = adding one YAML file in `configs/sites/`. **No core code
changes.** This guide is the contract for writing configs that survive
website changes.

## Minimal example

```yaml
slug: my-site                # ^[a-z0-9][a-z0-9-]*$
name: My Site
version: 1                   # BUMP whenever selectors change (shadow mode)
schema_version: 1
base_url: https://mysite.example.com
urls:                        # or sitemap_urls: / feed_urls:
  - https://mysite.example.com/items/1
crawl_interval_seconds: 86400
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: jsonld
        selector: "graph[?type=='Product'].name | [0]"
      - kind: css
        selector: "h1"
```

Validate immediately: `spiderforge validate-config`.

## Strategy kinds and preference order

Declare strategies in **stability order** — first success wins:

1. `jsonld` — structured data (`<script type="application/ld+json">`).
   jmespath over the normalized graph: `graph[?type=='Article'].headline | [0]`.
   Most stable signal on modern sites. **Always try this first.**
2. `microdata` — `itemprop="..."` attributes.
3. `attribute` — stable attributes: `data-*`, `itemprop`. Use
   `attribute: "datetime"` etc. to read a specific attribute.
4. `css` / `xpath` — geometry selectors. Prefer semantic classes; avoid
   positional selectors (`nth-child`, deep descendant chains) — they break
   first.
5. `regex` — pattern over the page text, one capture group.
6. `plugin` — escape hatch: a `SiteParserPlugin` subclass by dotted path.
   Needed only when the page cannot be expressed declaratively.

`attribute` is an optional second field for css/xpath/attribute kinds
(e.g. read `href`, `content`, `datetime` instead of text).

## Field types and transforms

Types: `str, int, float, bool, price_cents, datetime, url`.
Transforms run in order before strict coercion: `strip, lower, upper,
to_int, to_float, to_bool, price_to_cents, iso_date, split_first,
regex_extract`. A coercion failure counts as a strategy failure (selector
health), never a silent default.

`validate-config` also lints known-bad transform/type combinations: pairs
where the type coercion re-interprets the transform's output fail
validation. For example, a `price_to_cents` transform on a `price_cents`
field multiplies by 100 twice and stores prices 100x too high — declare
the type alone, never the transform. The same applies to any transform
whose output the declared type cannot accept (for example `to_float` on
an `int` field).

`required: true` fields gate storage: batches with missing required fields
are **quarantined**. By default that gate is batch-fatal — a single
incomplete record quarantines the whole batch, so a systemic breakage is
loud and the corpus stays clean. Feeds whose source legitimately
contains incomplete entries (a few year-less on-this-day events, say)
can opt into per-record gating instead:

```yaml
validation:
  partial_batches: true     # store complete records, quarantine only incomplete ones
```

The batch-level fill-rate verdict still runs and drives the alert
signal; only the data flow splits. Keep it off (the default) unless the
batch-fatal behaviour demonstrably amplifies a benign source tail.

## Sitemaps

Sites with large catalogs can declare `sitemap_urls` instead of (or in
addition to) hand-listed URLs:

```yaml
sitemap_urls:
  - https://shop.example.com/sitemap.xml
```

The scheduler expands each declared sitemap once per day: sitemap
indexes are followed one level deep, and the resulting URLs are
enqueued as discover jobs — deduped against `crawl_state`, so every
URL is crawled exactly on its schedule. The sitemap fetch itself is
direct (the robots gate still applies to every page fetch the worker
performs), and a declared sitemap that yields nothing logs a warning
rather than crawling silently.

## Feeds (RSS/Atom)

Sites whose content turns over by publication (news, blogs) can declare
`feed_urls` instead of (or in addition to) hand-listed URLs:

```yaml
feed_urls:
  - https://feeds.example.com/world/rss.xml
  - https://www.example.com/atom.xml
```

The scheduler expands each declared feed once per day: entry links are
enqueued as discover jobs — deduped against `crawl_state`, so every
article is crawled exactly on its schedule, capped at 200 new articles
per site per day. Only same-site http(s) links survive: fragments and
tracking query params (`utm_*`, `ocid`, `xtor`, ...) are stripped so the
same article carrying different tracking noise is not crawled twice.
The feed fetch itself is direct (the robots gate still applies to every
article fetch the worker performs), and a declared feed that yields
nothing logs a warning rather than crawling silently.

A feed-only site needs no `urls:` or `sitemap_urls:` — the feed links
are the whole crawl frontier.

### Feed-extract mode

For news-style sites, `feed_extract: true` builds records straight from
the feed entry metadata — **no article HTTP fetch, no robots gate, no
rate limiting** (nothing is requested):

```yaml
feed_urls:
  - https://feeds.example.com/world/rss.xml
feed_extract: true
language: en
retain_raw_html: false     # entry JSON is not worth keeping as raw pages
fields:
  - name: title
    type: str
    required: true
    strategies:
      - kind: json
        selector: title
  - name: summary
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: summary
  - name: published
    type: datetime
    required: true
    strategies:
      - kind: json
        selector: published
  - name: author
    type: str
    required: false
    default: ''
    strategies:
      - kind: json
        selector: author
```

The entry fields available to `json` selectors are `title`, `link`,
`summary`, `author`, `published`, `id`, and `updated` (all strings;
RFC 822 / ISO dates coerce via the `datetime` type). Refreshes re-read
the feed: an unchanged entry hash-skips, a changed one re-extracts, and
a due URL that has left the feed stops refreshing (`feed_entry_missing`
log line) instead of being fetched as HTML.

Two hard rules for feed-extract configs:

- Every `required` field must resolve via a `kind: json` strategy —
  there is no HTML document, and the default
  `max_missing_required_ratio: 0.0` quarantines any batch with a missing
  required field.
- Do not mix HTML `urls:` with `feed_extract: true`: explicit URLs are
  fetched as HTML with json-only selectors (everything quarantines), and
  their refreshes are skipped once they leave the feed.

## Language tagging

For multilingual corpora, declare the site's language and every stored
record carries it:

```yaml
language: en    # lowercase 2-3 letter segments, optionally qualified (be-tarask), or a project code (simple)
```

The value is injected as the `language` payload key on every record —
filterable via the repository's payload-key helpers (e.g.
`RecordRow.payload["language"] == "zu"`). Configs without `language`
store no key, so existing sites and their record hashes are untouched.
A real extracted field named `language` wins over the site tag.

## Wikipedia On this day (Wikimedia wave)

The `wiki-ontd-*.yaml` configs are **generated, not hand-written**:

```
uv run python scripts/generate_wiki_ontd.py --dry-run --limit 3   # census + preview
uv run python scripts/generate_wiki_ontd.py --limit 15            # write the first wave
```

The generator enumerates Wikipedia's language editions (site matrix),
census-probes each one's REST on-this-day feed once, and emits one
config per edition with curated content — 366 date URLs each,
`language:` tagged, harvesting all five type lists (selected, births,
deaths, events, holidays) into `{year, text, page_title}` records.
Only a minority of editions have content; empty ones are skipped, so
the census decides the wave size. Rerun periodically (wikis gain
curators, codes move); regeneration replaces files wholesale with
`version: 1` — selector changes happen inside the generator only.

Two deliberate choices for this source:

- `respect_robots: false` — `*.wikipedia.org/robots.txt` disallows
  `/api/` for generic wiki-UI crawlers; access to this public feed is
  governed by Wikimedia's [User-Agent
  policy](https://foundation.wikimedia.org/wiki/Policy:User-Agent_policy)
  instead, honoured via the generated `user_agent`.
- `retain_raw_html: false` — feed days are ~1-2MB of JSON; daily raw
  snapshots are noise.
- `validation.partial_batches: true` — the feed occasionally omits
  `year` on individual entries; per-record gating quarantines those
  entries instead of condemning the whole day-batch (issue #64).

Expect the initial backfill to take roughly a minute per language
(~1 req/s per wiki, ETag/304 makes the daily refresh near-free). The
census is serial and polite; throttled languages are re-probed once
after a pause, and a partial census resumes with `--only <lang>`.

## GDELT live news

News across 64 languages with zero per-outlet configs. A `gdelt:`
block declares a language; the scheduler queries the GDELT 2.0 DOC API
daily and every record is **metadata-extracted** from GDELT's own
article metadata (title, seendate, domain, sourcecountry, socialimage)
— the article page is never fetched, so no per-domain selectors,
robots checks, or rate limits engage:

```yaml
gdelt:
  sourcelang: eng       # 3-letter code (LOOKUP-LANGUAGES.TXT)
  timespan: 1d          # query window
  max_records: 200      # daily intake cap (GDELT's own max is 250)
```

The `gdelt-*.yaml` configs are generated (`scripts/generate_gdelt_configs.py`,
`--limit`/`--only` for wave control). Refreshes re-attach the cached
GDELT metadata; a due URL whose article left the query window stops
refreshing (`gdelt_entry_missing` log) instead of being fetched as
HTML. `sourcecountry` values are **FIPS 10-4 codes**, not ISO 3166.

GDELT etiquette: one request per 5 seconds per IP (enforced across
languages and retries), 429s are routine on shared IPs (bounded
exponential backoff, then a ~15-minute failure cache), and errors can
arrive as HTTP 200 plain text. Empty results are normal for small
languages (info log, nothing enqueued). GDELT's terms require citing
"GDELT Project" with a link to gdeltproject.org — the generated config
headers carry it.

## Curated feeds (quality tier)

Five scout-verified broadcaster feed families are generated
(`scripts/generate_feed_configs.py`, all `feed_extract` — records from
feed entry metadata, no article fetch):

| Prefix | Family | URL template |
|---|---|---|
| `bbc-*` | BBC World Service | `https://feeds.bbci.co.uk/{service}/rss.xml` |
| `voa-*` | VOA language services | `https://{host}/api/` (per-language hosts) |
| `dw-*` | DW | `https://rss.dw.com/xml/rss-{code}-all` (en/de/ar/ru only) |
| `trt-*` | TRT Afrika | `https://www.trtafrika.com/{code}/feed/rss.xml` |
| `f24-*` | France 24 | `https://www.france24.com/{code}/rss` |

One-off hand-written configs: `isolezwe-zu` (isiZulu), `maroela-af`
(Afrikaans), `iol-en`, `news24-en` (redirecting feed declared at its
final URL), `aljazeera-en`, `aljazeera-ar` (rotating UUID — re-scrape
the homepage when it breaks). BBC live-page items lack pubDate on
~14% of items — `published` is optional for BBC configs only.

Verified negatives (scouted 2026-12-14, deliberately not configured):
isiXhosa, Sesotho, Setswana, Sepedi, Tshivenda, Xitsonga, and siSwati
have no live news feeds; RFI language editions, SBS, and CGTN are
bot-walled or feedless. Those languages need HTML scraping or another
strategy — out of scope for this phase. Feeds rot: the worker's
`feed_fetch_failed`/`feed_empty` warnings are the tripwire.

## Link discovery (optional frontier)

By default only the URLs in `urls:` (and `sitemap_urls:`) are crawled.
Sites whose content pages are not enumerated anywhere can opt into link
following: every crawled page is scanned for links, and matching,
never-seen URLs are enqueued as discover jobs — fetched under the same
per-site rate limit as everything else.

```yaml
discovery:
  link_selector: "a[href]"          # default
  allow: ["*/products/*"]           # fnmatch globs; at least one must match
  deny: ["*/cart*", "*/checkout*"]  # deny wins
  max_new_urls_per_page: 50         # default; per-page cap on new URLs
```

Only same-site http(s) links are considered (fragments are stripped), and
links already in `crawl_state` are never re-enqueued. Leave `discovery:`
absent to keep exact-config crawling.

## Parser plugins and the crawl frontier

A site with `parser_plugin:` set can also extend the frontier from code.
`SiteParserPlugin` subclasses may implement `discover_urls(page, config)`
and return hrefs to enqueue after every processed page — the escape hatch
for navigation that cannot be expressed with link selectors (exotic
pagination, JS-built sibling links):

```python
class MySitePlugin(SiteParserPlugin):
    def discover_urls(self, page, config):
        return [a.attrib["href"] for a in page.selector.css("a.next-page")]
```

Return `None` (the default) to add nothing. Returned hrefs may be
relative — they are resolved against the fetched page. Core keeps the
guardrails: same-site http(s) only, fragments stripped, duplicates
dropped, and URLs already in `crawl_state` never re-enqueued. Plugin
URLs are NOT matched against the `discovery:` allow/deny globs — the
plugin is trusted site-specific code — and the site's rate limit still
applies when the jobs are fetched.

## Entity identity

Two optional per-field flags give records identity handles for queries.
Both are stored as indexed columns and both have the same trade-off: the
fields must be **stable site-issued identifiers** (sku, article number,
slug) — never price, title, or anything that changes with the deal. A
volatile key fragments identity across queries.

- `is_business_key: true` — the record's business identity, stored on
  `records.business_key`.
- `is_stable_key: true` — the entity identity that **survives URL
  changes**, stored on `records.stable_key`. Sites that re-slug the same
  product daily (appending the date to the slug) create a new URL and a
  new record every day; grouping by `stable_key` gives cross-URL history:

  `SELECT * FROM records WHERE stable_key = '<slug>' ORDER BY fetched_at`

  Use a JSON-LD sku when the site publishes one; otherwise extract the
  stable part of the slug from the canonical URL:

  ```yaml
  - name: slug
    type: str
    required: false
    default: ""
    is_stable_key: true
    strategies:
      - kind: css
        selector: 'meta[property="og:url"]'
        attribute: content
        transforms:
          - name: regex_extract
            args: ["([^/]+?)-[0-9]{8}(?:-[0-9]+)?$"]
  ```

Both columns are `varchar(256)`: keys are stored verbatim when short;
overlong keys (e.g. wiki-ontd marks the whole event text as its
business key) are replaced with their sha256, so identity stays unique
without truncation collisions.

## robots.txt

Crawling is polite by default: the worker fetches `robots.txt` once per
origin (cached for an hour), matches the site's declared `user_agent`
(falling back to `SpiderforgeBot`), and skips disallowed paths with a
`spiderforge_robots_skips_total` metric and a log line. Skipped URLs stay
on their normal crawl interval so rule changes are picked up. If the
robots.txt itself is unreachable with a server error, fetching fails
closed (the site is treated as disallowed) until the cache entry expires;
a 4xx means no rules.

Set `respect_robots: false` only when you have explicit permission or the
site's robots.txt is unusable.

## API sources — query the backend the way the app does

JS-SPA sites (the takealot class) render product data client-side from
JSON endpoints; the HTML page is bot-walled while the API serves its own
anonymous web visitors. For these sites, declare the backend endpoint and
extract from JSON instead of HTML:

```yaml
api:
  product_url_template: "https://api.shop.example.com/products/{id}"
  id_regex: "/p/([0-9]+)"        # first capture group = the id
  headers:                       # app-style headers (optional)
    X-App-Client: web
  tls_profile: chrome            # curl_cffi impersonate target (optional)
  method: GET                    # or POST
  body_template: '{"id": "{id}"}'  # POST bodies only
```

The page URL remains the crawl unit: the worker derives the API URL from
it (`{id}` substitution), fetches with device impersonation (JA3/JA4
TLS fingerprint, HTTP/2, header order), and `json` strategies run
jmespath over the decoded body:

```yaml
fields:
  - name: name
    type: str
    required: true
    strategies:
      - kind: json
        selector: "product.name"
  - name: price_cents
    type: price_cents
    required: true
    strategies:
      - kind: json
        selector: "product.price.amount"
```

Multi-item API responses (search/listing endpoints) use
`items: {kind: json, selector: "results"}` and per-item selectors.
The raw JSON body is retained like any other fetch (typed
`application/json` in `raw_pages`). Same rate limits, retries, and
circuit breaker as HTML fetches; declare only public unauthenticated
endpoints. See [issue #44](https://github.com/JepStar990/spiderforge/issues/44).

## Raw-page retention

Every fetched body (HTML or JSON) is retained for retroactive
re-extraction, on by default:

```yaml
retain_raw_html: true
```

Bodies are gzip-compressed at rest in the `raw_pages` table; one row per
content version of a URL (identical bytes are never stored twice).
Re-extraction can replay the exact bytes that produced any stored or
quarantined batch — no live re-fetch required. Set `retain_raw_html:
false` only for sites whose pages are ephemeral noise.

Retention is server-wide: `SPIDERFORGE_RAW_RETENTION_DAYS` (default `0` =
keep forever). Operators who offload raw pages to cloud storage can set a
rolling window (e.g. `3`) so the server keeps only recent captures; the
scheduler tick enforces it.

## Proxies

Sites that block datacenter IPs declare a proxy list; every fetch for the
site — **robots.txt included** — is routed through the listed proxies in
round-robin order:

```yaml
proxy:
  urls:
    - http://user:pass@proxy1.example.com:8080
    - http://user:pass@proxy2.example.com:8080
```

No-proxy remains the default. One transport client / browser context is
kept per distinct proxy URL, shared across sites that use it. Rate
limits, retries, and the circuit breaker all key on the target domain —
a proxy changes who the site sees, never how politely it is crawled.
See [ADR 0004](adrs/0004-proxy-transport.md).

## Rate limits — stay polite

```yaml
rate_limit:
  bucket: {rate: 2.0, burst: 4}          # sustained req/s + burst
  aimd:
    initial_concurrency: 2
    max_concurrency: 6
    window_requests: 20
    error_ratio_threshold: 0.05
    latency_p99_ms: 3000.0
  circuit_breaker:
    failure_threshold: 0.5
    min_samples: 20
    recovery_timeout_s: 60.0
    half_open_probes: 2
```

429s never break the circuit. Retries only cover 429/500/502/503/timeouts.

## The version protocol (anti-breakage)

1. Site changes → selectors fail → alerts fire (`SelectorUnhealthy`,
   quarantine rate up).
2. Fix the selectors in the YAML **and bump `version`**.
3. The new config runs in **shadow mode**: parses alongside the active
   config, storage untouched. After 10 clean batches it auto-promotes.
4. Editing selectors WITHOUT a version bump fires `SchemaDriftDetected`.

## Authenticated sites

Login-walled or session-gated sites declare an `auth:` block. Cookies are
applied in the transport layer on both fetch paths (httpx and Playwright);
a `login:` flow runs in the browser before the fetch.

```yaml
auth:
  cookies:                        # inline cookies, applied to every request
    - name: session
      value: "s3ss10n-t0ken"
      domain: ".example.com"      # optional; domainless binds to the fetched URL
      path: "/"
  cookie_file: cookies/example.txt  # Netscape cookies.txt, relative to this file
  login:                          # browser login flow — requires_js: true required
    login_url: https://example.com/login
    username_env: EXAMPLE_USER    # credentials come from env vars, NEVER inline
    password_env: EXAMPLE_PASS
    username_selector: "#username"
    password_selector: "#password"
    submit_selector: "button[type=submit]"
    session_ttl_s: 900            # re-run the login when the session is this old
```

- `cookie_file` is parsed once at config load time and merged into
  `cookies` — the transport never touches the filesystem, and a missing
  or malformed file fails `validate-config` (loud, not silent).
- `login:` requires `requires_js: true` (a static fetch cannot interact
  with a form) — the combination is rejected at load time.
- The login runs before the fetch and the resulting session cookie is
  reused across fetches until `session_ttl_s` expires. If the referenced
  env vars are not set the fetch fails with a permanent error (visible in
  URL state and alerts), never a silent anonymous crawl.

## JS-heavy sites

```yaml
requires_js: true
browser_budget: 1          # concurrent pages per site
browser_timeout_s: 30.0
```

Static fetch remains the default (fast, conditional GETs). JS sites use
Playwright with a bounded pool and rely on content-hash skipping for
incremental crawls.

### Page actions (browser-only)

Content behind "load more" buttons, tabs, or infinite scroll is
unreachable after plain rendering. Declare `page_actions` — browser
interactions executed **in order** after navigation, before extraction:

```yaml
requires_js: true          # required — actions run in the browser only
page_actions:
  - kind: click
    selector: "button.load-more"
    count: 3               # click it up to 3 times
  - kind: scroll
    selector: body         # scroll to the bottom, N times (infinite scroll)
    count: 2
  - kind: wait_for
    selector: "article.product"   # pause until this appears (page default timeout)
```

`wait_for` is the deterministic way to handle slow-rendering content —
prefer it over scrolling when the target is known. A config declaring
`page_actions` without `requires_js: true` is rejected at load time (the
actions would otherwise be silently ignored).
