"""Prometheus metrics — the observability contract of the system.

Every reliability signal has a metric: success/failure/parse rates, response
times, selector failures, breaker states, queue depth. Alert rules in
deploy/prometheus/alerts.yml build on these names.
"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram, Info

# --- fetch layer ------------------------------------------------------------ #

HTTP_REQUESTS = Counter(
    "spiderforge_http_requests_total",
    "HTTP requests by site and response status",
    ["site", "status"],
)

FETCH_DURATION = Histogram(
    "spiderforge_fetch_duration_seconds",
    "Fetch latency in seconds",
    ["site"],
    buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 30),
)

HTTP_304_TOTAL = Counter(
    "spiderforge_http_304_total",
    "Conditional requests answered with 304 (zero-body revalidation)",
    ["site"],
)

HASH_SKIP_TOTAL = Counter(
    "spiderforge_hash_skip_total",
    "Pages skipped because the content hash was unchanged",
    ["site"],
)

RETRIES_TOTAL = Counter(
    "spiderforge_retries_total",
    "Retry attempts (429/500/502/503/timeout only)",
    ["site"],
)

FETCH_ERRORS = Counter(
    "spiderforge_fetch_errors_total",
    "Fetch failures by class",
    ["site", "type"],  # retryable_exhausted | permanent | network | timeout
)

ROBOTS_SKIPS = Counter(
    "spiderforge_robots_skips_total",
    "URLs skipped because robots.txt disallows them",
    ["site"],
)

DISCOVERED_LINKS = Counter(
    "spiderforge_discovered_links_total",
    "New URLs enqueued by link discovery",
    ["site"],
)

# --- rate limiting ---------------------------------------------------------- #

CIRCUIT_BREAKER_STATE = Gauge(
    "spiderforge_circuit_breaker_state",
    "Circuit breaker state per domain: 0=closed 1=open 2=half_open",
    ["domain"],
)

AIMD_CAPACITY = Gauge(
    "spiderforge_aimd_capacity",
    "Current AIMD concurrency capacity per domain",
    ["domain"],
)

TOKEN_BUCKET_WAIT = Histogram(
    "spiderforge_token_bucket_wait_seconds",
    "Time spent waiting for a rate-limit token",
    ["domain"],
    buckets=(0.01, 0.05, 0.1, 0.5, 1, 5, 10, 30),
)

# --- pipeline --------------------------------------------------------------- #

URL_STATES = Counter(
    "spiderforge_url_state_transitions_total",
    "Crawl-state transitions",
    ["site", "state"],  # active | dead | error
)

QUEUE_SIZE = Gauge("spiderforge_queue_size", "Jobs waiting in the queue")
QUEUE_OLDEST_AGE = Gauge(
    "spiderforge_queue_oldest_job_age_seconds",
    "Age of the oldest queued job — the expiry-policy alarm signal (issue #79)",
)
BUILD_INFO = Info(
    "spiderforge_build_info",
    "Deployed git sha and worker identity — deployment-consistency verification",
)
COORDINATION_FAILURES = Counter(
    "spiderforge_rate_limit_coordination_failures_total",
    "Jobs deferred because shared rate-limit coordination (Redis) was unavailable "
    "— fail-closed: nothing was fetched under a weakened budget",
)

RAW_PAGES_STORED = Counter(
    "spiderforge_raw_pages_stored_total",
    "Raw fetched bodies persisted for re-extraction",
    ["site"],
)

RAW_PAGE_BYTES = Counter(
    "spiderforge_raw_page_bytes_total",
    "Uncompressed bytes of retained raw bodies",
    ["site"],
)

RECORDS_STORED = Counter(
    "spiderforge_records_stored_total", "Validated records written", ["site"]
)

QUARANTINED = Counter(
    "spiderforge_quarantined_total",
    "Records/batches quarantined instead of stored",
    ["site"],
)

# --- extraction & validation (Phase 3) -------------------------------------- #

SELECTOR_FAILURES = Counter(
    "spiderforge_selector_failures_total",
    "Selector strategy failures",
    ["site", "field", "kind"],
)

SELECTOR_CONSECUTIVE_FAILURES = Gauge(
    "spiderforge_selector_consecutive_failures",
    "Consecutive failures per selector strategy (>=50 = unhealthy)",
    ["site", "field", "kind"],
)

FIELD_FILL_RATE = Gauge(
    "spiderforge_field_fill_rate",
    "24h fill rate per field (1.0 = fully populated)",
    ["site", "field"],
)

MISSING_FIELDS = Counter(
    "spiderforge_missing_fields_total",
    "Missing required fields",
    ["site", "field"],
)

DRIFT_DETECTED = Counter(
    "spiderforge_schema_drift_total", "Schema fingerprint drift detections", ["site"]
)

PROMOTIONS = Counter(
    "spiderforge_shadow_promotions_total",
    "Shadow-mode parser promotions",
    ["site"],
)
