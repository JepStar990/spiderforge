"""Strict data contracts — the single source of truth for the whole system.

Every model uses ``extra="forbid"``: unknown keys are rejected, so a typo in a
site config or a field rename in the storage layer fails loudly instead of
silently dropping data. Scalar coercion is strict: ``"123"`` never becomes
``123`` — all coercion happens explicitly in the declared ``transform`` stage
of an extraction strategy.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field

# Two strictness tiers:
#  - _STRICT: runtime models, constructed in code — any coercion is a bug.
#  - _CONFIG: site config models, loaded from YAML — strings must coerce to
#    enums (YAML has no enums), but unknown keys are still forbidden.
_STRICT = ConfigDict(extra="forbid", strict=True)
_CONFIG = ConfigDict(extra="forbid")


class StrategyKind(StrEnum):
    """How a selector strategy resolves a value from the page."""

    JSONLD = "jsonld"  # jmespath expression into <script type="application/ld+json">
    MICRODATA = "microdata"  # itemprop= attribute
    ATTRIBUTE = "attribute"  # stable attribute: data-*, itemtype, ...
    CSS = "css"
    XPATH = "xpath"
    REGEX = "regex"  # regex with one capture group over page text
    PLUGIN = "plugin"  # site-specific parser plugin (exotic sites only)
    JSON = "json"  # jmespath expression into the decoded JSON API body


class TransformName(StrEnum):
    """Declarative post-processing applied after a strategy resolves a value."""

    STRIP = "strip"
    LOWER = "lower"
    UPPER = "upper"
    TO_INT = "to_int"
    TO_FLOAT = "to_float"
    TO_BOOL = "to_bool"
    PRICE_TO_CENTS = "price_to_cents"  # "$1,234.56" -> 123456
    ISO_DATE = "iso_date"  # normalize common date formats to ISO
    SPLIT_FIRST = "split_first"  # "a, b" -> "a"
    REGEX_EXTRACT = "regex_extract"  # apply regex, take first capture group


class FieldType(StrEnum):
    """Target type a field must be coerced to before it counts as extracted."""

    STR = "str"
    INT = "int"
    FLOAT = "float"
    BOOL = "bool"
    PRICE_CENTS = "price_cents"
    DATETIME = "datetime"
    URL = "url"


class ItemsKind(StrEnum):
    """How repeatable items are located on the page."""

    SINGLE = "single"  # one record per page
    JSONLD = "jsonld"  # jmespath selecting an array inside the JSON-LD block
    JSON = "json"  # jmespath selecting an array inside the JSON API body
    CSS = "css"  # CSS selector delimiting the repeating container
    XPATH = "xpath"


class FetchSource(StrEnum):
    NETWORK = "network"
    NOT_MODIFIED = "not_modified"  # HTTP 304, no body transferred
    CACHED = "cached"  # served from an internal cache


class CrawlStateEnum(StrEnum):
    ACTIVE = "active"
    DEAD = "dead"  # 404/403 — dropped from rotation, never retried
    ERROR = "error"  # retries exhausted or unrecoverable problem


class ValidationAction(StrEnum):
    STORE = "store"
    QUARANTINE = "quarantine"


# --------------------------------------------------------------------------- #
# Site configuration — one YAML file per site, git-versioned
# --------------------------------------------------------------------------- #


class TransformSpec(BaseModel):
    model_config = _CONFIG

    name: TransformName
    args: list[str] = Field(default_factory=list)


class SelectorStrategy(BaseModel):
    """One way to resolve a field. Strategies are ordered: first success wins."""

    model_config = _CONFIG

    kind: StrategyKind
    # jsonld: jmespath; microdata/attribute: attribute name; css/xpath: selector;
    # regex: pattern with one capture group; plugin: method name on the plugin.
    selector: str
    # For css/xpath/attribute: which attribute to read (content, href, src, ...).
    attribute: str | None = None
    transforms: list[TransformSpec] = Field(default_factory=list)
    description: str = ""


class FieldSpec(BaseModel):
    """A single extracted field with its ordered fallback chain of strategies."""

    model_config = _CONFIG

    name: str
    type: FieldType
    required: bool = True
    is_business_key: bool = False  # business keys participate in dedupe
    # Entity identity across URLs (sku, slug-minus-date). Stored on records
    # as stable_key so history queries can group re-slugged pages.
    is_stable_key: bool = False
    default: Any | None = None  # used when a non-required field cannot be extracted
    strategies: list[SelectorStrategy] = Field(min_length=1)
    description: str = ""


class BucketConfig(BaseModel):
    """Token bucket: sustained rate and burst allowance, per domain."""

    model_config = _CONFIG

    rate: float = Field(default=1.0, gt=0, description="tokens per second")
    burst: int = Field(default=1, ge=1)


class AimdConfig(BaseModel):
    """Additive-increase/multiplicative-decrease concurrency limiter.

    After every ``window_requests`` outcomes: if the error ratio exceeds
    ``error_ratio_threshold`` or the window p99 latency exceeds
    ``latency_p99_ms``, halve the capacity (never below 1); otherwise add
    ``additive_step`` (never above ``max_concurrency``).
    """

    model_config = _CONFIG

    initial_concurrency: int = Field(default=2, ge=1)
    max_concurrency: int = Field(default=10, ge=1)
    window_requests: int = Field(default=20, ge=5)
    error_ratio_threshold: float = Field(default=0.02, ge=0, le=1)
    latency_p99_ms: float = Field(default=3000, gt=0)
    additive_step: int = Field(default=1, ge=1)


class BreakerConfig(BaseModel):
    """Per-domain circuit breaker. 429 never breaks the circuit — it signals
    rate limiting, not target breakage."""

    model_config = _CONFIG

    failure_threshold: float = Field(default=0.5, gt=0, le=1)
    min_samples: int = Field(default=20, ge=1)
    recovery_timeout_s: float = Field(default=60, gt=0)
    half_open_probes: int = Field(default=2, ge=1)
    breaking_statuses: set[int] = Field(default_factory=lambda: {500, 502, 503})


class RateLimitConfig(BaseModel):
    model_config = _CONFIG

    bucket: BucketConfig = Field(default_factory=BucketConfig)
    aimd: AimdConfig = Field(default_factory=AimdConfig)
    circuit_breaker: BreakerConfig = Field(default_factory=BreakerConfig)


class RetryConfig(BaseModel):
    """Retry ONLY these outcomes — 404/403/other 4xx and validation failures
    are never retried."""

    model_config = _CONFIG

    max_retries: int = Field(default=3, ge=0)
    base_delay_s: float = Field(default=1.0, gt=0)
    max_delay_s: float = Field(default=60.0, gt=0)
    retryable_statuses: set[int] = Field(default_factory=lambda: {429, 500, 502, 503})


class ItemsConfig(BaseModel):
    model_config = _CONFIG

    kind: ItemsKind = ItemsKind.SINGLE
    selector: str | None = None  # required unless kind == SINGLE


class AuthCookie(BaseModel):
    """One cookie applied to every request/browser context for a site."""

    model_config = _CONFIG

    name: str
    value: str
    domain: str | None = None  # optional — defaults to the fetched URL's host
    path: str = "/"


class LoginConfig(BaseModel):
    """Browser login flow, run before fetching a login-gated site.

    Credentials are NEVER inline in the config: ``username_env`` and
    ``password_env`` name environment variables the operator sets outside
    the repo, so secrets stay out of git.
    """

    model_config = _CONFIG

    login_url: str
    username_env: str
    password_env: str
    username_selector: str
    password_selector: str
    submit_selector: str
    # Re-run the login when the cached browser session is older than this.
    session_ttl_s: float = Field(default=900, gt=0)


class PageActionConfig(BaseModel):
    """One browser interaction, executed in order before extraction.

    ``click`` presses the selector (a "load more" button, a tab) up to
    ``count`` times; ``scroll`` scrolls to the bottom ``count`` times
    (infinite-scroll feeds); ``wait_for`` pauses until the selector
    exists (content that appears after a delay). Browser-only — the
    loader rejects page_actions on sites without ``requires_js``.
    """

    model_config = _CONFIG

    kind: Literal["click", "scroll", "wait_for"]
    selector: str
    count: int = Field(default=1, ge=1)  # clicks or scrolls


class ProxyConfig(BaseModel):
    """Per-site proxy transport with round-robin rotation.

    Absent by default — direct connections are the normal path (ADR
    0004). When declared, every fetch for the site (robots.txt included)
    is routed through the listed proxies in rotation, so a site that
    blocks datacenter IPs still sees one transport for everything.
    Politeness machinery is unchanged: rate limits, retries, and the
    circuit breaker all key on the target domain.
    """

    model_config = _CONFIG

    urls: list[str] = Field(min_length=1)


class ApiSourceConfig(BaseModel):
    """Fetch data from the site's own backend API instead of its HTML.

    JS-SPA sites render product data client-side from JSON endpoints; the
    page is bot-walled while the API serves its own anonymous web visitors
    (issue #44). The fetcher impersonates a browser at the TLS/HTTP layer
    and asks the declared endpoint. The page URL remains the crawl unit:
    ``id_regex`` extracts the product id from it (first capture group) and
    substitutes it into ``product_url_template``.
    """

    model_config = _CONFIG

    product_url_template: str
    id_regex: str
    headers: dict[str, str] = Field(default_factory=dict)
    tls_profile: str = "chrome"  # curl_cffi impersonate target
    method: Literal["GET", "POST"] = "GET"
    body_template: str | None = None  # POST bodies: {id} substituted


class ApiDiscoveryConfig(BaseModel):
    """Harvest product page URLs from a site's open search/listing API.

    SPA catalogs with no sitemap product URLs (issue #53): the scheduler
    pages through the declared endpoint daily and enqueues unseen page
    URLs. The normal crawl path takes over from there. GraphQL backends
    (mrprice) use POST with a body_template and their required headers.
    """

    model_config = _CONFIG

    url_template: str  # {page} substituted with 1..max_pages
    url_field: str  # jmespath selecting URL paths in the response
    max_pages: int = Field(default=3, ge=1, le=50)
    method: Literal["GET", "POST"] = "GET"
    headers: dict[str, str] = Field(default_factory=dict)
    body_template: str | None = None  # POST bodies: {page} substituted


class GdeltConfig(BaseModel):
    """Per-language live-news discovery via the GDELT 2.0 DOC API.

    The stage queries GDELT daily for articles in ``sourcelang`` and
    attaches each article's metadata to a crawl job as
    ``CrawlJob.document_meta`` — records are always metadata-extracted,
    never fetched (the feed-extract mechanics, generalized).
    """

    model_config = _CONFIG

    sourcelang: str = Field(pattern=r"^[a-z]{3}$")
    timespan: str = "1d"  # GDELT timespan window (15min/24h/1d/7d/...)
    max_records: int = Field(default=200, ge=1, le=250)  # GDELT maxrecords cap


class AuthConfig(BaseModel):
    """Optional authentication for login-walled or session-gated sites.

    Cookies (inline or from a Netscape cookies.txt file) are applied in
    the transport layer on both the HTTP and Playwright paths. A ``login``
    flow runs in the browser before the fetch (requires_js sites only).
    """

    model_config = _CONFIG

    cookies: list[AuthCookie] = Field(default_factory=list)
    # Netscape cookies.txt, resolved relative to the site config file and
    # merged into ``cookies`` at load time — the transport never touches
    # the filesystem.
    cookie_file: str | None = None
    login: LoginConfig | None = None


class DiscoveryConfig(BaseModel):
    """Optional link discovery: follow links found on crawled pages.

    Absent by default — sites are crawled exactly as configured. When
    present, every crawled page is scanned with ``link_selector`` and
    matching unseen links are enqueued as discover jobs (same site rate
    limit applies when they are fetched).
    """

    model_config = _CONFIG

    # CSS selector for the <a> elements to consider (href read directly).
    link_selector: str = "a[href]"
    # fnmatch-style globs against the absolute URL (after fragment strip).
    # A link is followed when it matches at least one allow and no deny.
    allow: list[str] = Field(default_factory=lambda: ["*"])
    deny: list[str] = Field(default_factory=list)
    # Per-page cap: never enqueue more than this many NEW urls from one page.
    max_new_urls_per_page: int = Field(default=50, ge=0)


class ValidationConfig(BaseModel):
    """Thresholds that decide store vs quarantine and alert firing."""

    model_config = _CONFIG

    # Any batch whose ratio of required-missing records exceeds this is quarantined.
    max_missing_required_ratio: float = Field(default=0.0, ge=0, le=1)
    # Alert when a field's fill rate (over the sliding window) drops below this.
    fill_rate_alert_threshold: float = Field(default=0.9, ge=0, le=1)
    # Per-record gating instead of batch-fatal quarantine: a failed batch is
    # split — records missing a required field are quarantined individually,
    # complete records are stored. The batch fill-rate verdict still runs and
    # drives the alert signal. Off by default so existing sites keep
    # batch-atomic quarantine.
    partial_batches: bool = False


class SiteConfig(BaseModel):
    """The complete declaration of one site. Everything is configuration —
    no extraction logic lives in core code."""

    model_config = _CONFIG

    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]*$")
    name: str
    version: int = Field(default=1, ge=1)
    schema_version: Literal[1] = 1
    base_url: str
    allowed_domains: list[str] = Field(default_factory=list)
    urls: list[str] = Field(default_factory=list)  # explicit target URLs
    sitemap_urls: list[str] = Field(default_factory=list)
    # RSS/Atom feeds; article links are harvested by feed ingestion.
    feed_urls: list[str] = Field(default_factory=list)
    # Build records straight from feed entry metadata — no article fetch.
    feed_extract: bool = False
    crawl_interval_seconds: int = Field(default=86400, gt=0)

    requires_js: bool = False
    browser_budget: int = Field(default=1, ge=1)
    browser_timeout_s: float = Field(default=30, gt=0)

    # Polite-by-default crawling. Set false only when the operator has
    # explicit permission or the site's robots.txt is broken beyond use.
    respect_robots: bool = True

    # Keep every fetched body (HTML/JSON) for retroactive re-extraction.
    # Off by exception only: sites whose pages are ephemeral noise.
    retain_raw_html: bool = True

    request_timeout_s: float = Field(default=30, gt=0)
    user_agent: str | None = None
    # Language code (lowercase 2-3 letter segments, optionally qualified
    # like be-tarask/zh-min-nan, or a project code like simple — the
    # Wikimedia site-matrix shape); injected into every record payload so
    # a multilingual corpus stays filterable by language.
    language: str | None = Field(default=None, pattern=r"^[a-z]{2,10}(-[a-z]{2,10})*$")
    headers: dict[str, str] = Field(default_factory=dict)
    auth: AuthConfig | None = None  # login-walled / session-gated sites
    proxy: ProxyConfig | None = None  # datacenter-IP-blocked sites
    api: ApiSourceConfig | None = None  # fetch JSON from the site's backend API
    api_discovery: ApiDiscoveryConfig | None = None  # harvest page URLs from a search API
    gdelt: GdeltConfig | None = None  # per-language live-news discovery (GDELT DOC API)

    items: ItemsConfig = Field(default_factory=ItemsConfig)
    fields: list[FieldSpec] = Field(min_length=1)
    parser_plugin: str | None = None  # exotic sites only — keep core untouched
    discovery: DiscoveryConfig | None = None  # link following, off by default
    page_actions: list[PageActionConfig] = Field(default_factory=list)  # requires_js

    rate_limit: RateLimitConfig = Field(default_factory=RateLimitConfig)
    retry: RetryConfig = Field(default_factory=RetryConfig)
    validation: ValidationConfig = Field(default_factory=ValidationConfig)

    def effective_domains(self) -> list[str]:
        """Allowed domains, defaulting to the base_url's hostname (no port —
        rate limits are per host; the worker keys by bare hostname too)."""
        if self.allowed_domains:
            return self.allowed_domains
        return [urlparse(self.base_url).hostname or ""]


# --------------------------------------------------------------------------- #
# Runtime contracts exchanged between components
# --------------------------------------------------------------------------- #


class FetchRequest(BaseModel):
    """Everything the transport needs to perform one fetch."""

    model_config = _STRICT

    url: str
    site_slug: str
    etag: str | None = None  # for conditional requests
    last_modified: str | None = None
    timeout_s: float = 30
    requires_js: bool = False
    headers: dict[str, str] = Field(default_factory=dict)
    # Authentication: cookies applied by both fetchers; login run by the
    # browser fetcher before the fetch (site config guarantees login
    # implies requires_js).
    cookies: list[AuthCookie] = Field(default_factory=list)
    login: LoginConfig | None = None
    # Browser interactions executed after navigation, before extraction
    # (site config guarantees page_actions implies requires_js).
    page_actions: list[PageActionConfig] = Field(default_factory=list)
    # The proxy this fetch must go through, already resolved by the
    # worker's rotation — None means a direct connection.
    proxy: str | None = None


class FetchResult(BaseModel):
    model_config = _STRICT

    url: str
    status_code: int | None = None  # None on network-level errors
    headers: dict[str, str] = Field(default_factory=dict)
    body: bytes | None = None
    content_hash: str | None = None  # sha256 of body
    etag: str | None = None
    last_modified: str | None = None
    fetched_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    fetch_ms: float = 0.0
    source: FetchSource = FetchSource.NETWORK
    error: str | None = None


class CrawlJob(BaseModel):
    """One unit of queue work. Plain data — JSON-serializable for arq."""

    model_config = _STRICT

    site_slug: str
    url: str
    kind: Literal["discover", "refresh"] = "refresh"
    enqueued_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    attempts: int = 0  # fetch attempts so far; survives queue re-delivery
    # Metadata-extract jobs (feeds, GDELT) carry the entry's string
    # metadata as the whole document; None for every normal (HTML/API) job.
    document_meta: dict[str, str] | None = None


class CrawlState(BaseModel):
    """Persisted per-URL incremental-crawl state."""

    model_config = _STRICT

    url: str
    site_slug: str
    state: CrawlStateEnum = CrawlStateEnum.ACTIVE
    etag: str | None = None
    last_modified: str | None = None
    content_hash: str | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_error: str | None = None
    error_count: int = 0
    next_due_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class RawExtraction(BaseModel):
    """One unvalidated record straight out of the extractor."""

    model_config = _STRICT

    payload: dict[str, Any]
    # field name -> "kind:selector" provenance for the audit trail
    field_sources: dict[str, str] = Field(default_factory=dict)


class ExtractionResult(BaseModel):
    model_config = _STRICT

    items: list[RawExtraction] = Field(default_factory=list)
    # Runtime selector health deltas: (field, strategy_index) -> outcome
    health_events: list[tuple[str, int, bool]] = Field(default_factory=list)


class ScrapedRecord(BaseModel):
    """A fully validated record — the only thing allowed into storage."""

    model_config = _STRICT

    site_slug: str
    url: str
    fetched_at: datetime
    payload: dict[str, Any]
    field_sources: dict[str, str] = Field(default_factory=dict)
    record_hash: str  # sha256 of canonical payload — content dedupe
    business_key: str | None = None
    # Entity identity that survives URL changes (daily re-slugged deals):
    # the query handle for cross-URL history, e.g. price over time.
    stable_key: str | None = None


class FieldIssue(BaseModel):
    model_config = _STRICT

    field: str
    error: str
    strategy_used: str | None = None


class Anomaly(BaseModel):
    model_config = _STRICT

    field: str
    description: str
    observed: float
    expected_mean: float
    z_score: float


class ValidationReport(BaseModel):
    """The gatekeeper's verdict on one batch of records."""

    model_config = _STRICT

    ok: bool
    action: ValidationAction
    issues: list[FieldIssue] = Field(default_factory=list)
    missing_fields: dict[str, int] = Field(default_factory=dict)  # field -> count
    is_duplicate: bool = False
    anomalies: list[Anomaly] = Field(default_factory=list)
    schema_fingerprint: str = ""
    drift_detected: bool = False
    # partial_batches sites: the per-record split outcome (0/0 = not
    # applicable, i.e. the site is batch-atomic). Records themselves are
    # not embedded — the quarantine rows already persist each payload.
    store_count: int = 0
    quarantine_count: int = 0
