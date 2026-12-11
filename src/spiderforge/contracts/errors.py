"""Typed exception hierarchy — every failure mode is a distinct type.

The retry policy keys off these types: only ``RetryableFetchError`` is ever
retried. Validation and configuration failures are never retried; they are
quarantined or rejected outright.
"""

from __future__ import annotations


class SpiderforgeError(Exception):
    """Base class for every spiderforge error."""


# --- configuration ---------------------------------------------------------- #


class ConfigError(SpiderforgeError):
    """A site config file is invalid or unsupported."""


class ConfigSchemaVersionError(ConfigError):
    """The config uses a schema_version newer than this code supports."""


# --- fetching --------------------------------------------------------------- #


class FetchError(SpiderforgeError):
    """Base class for fetch-layer failures."""

    def __init__(self, url: str, message: str) -> None:
        super().__init__(f"{message}: {url}")
        self.url = url
        self.message = message


class RetryableFetchError(FetchError):
    """429/500/502/503/timeout — the ONLY fetch failures that may be retried.

    ``retry_after`` carries the server's Retry-After value (seconds) when
    present; the backoff policy must respect it.
    """

    def __init__(
        self,
        url: str,
        message: str,
        *,
        status_code: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(url, message)
        self.status_code = status_code
        self.retry_after = retry_after


class FetchTimeoutError(RetryableFetchError):
    """Connect/read timeout."""


class NetworkError(RetryableFetchError):
    """Connection-level failure: DNS, refused, reset, TLS."""


class PermanentFetchError(FetchError):
    """404/403/other non-retryable HTTP statuses. Never retried."""

    def __init__(self, url: str, message: str, *, status_code: int | None = None) -> None:
        super().__init__(url, message)
        self.status_code = status_code


class CircuitOpenError(FetchError):
    """The domain's circuit breaker is OPEN — fail fast, do not call the target."""


class RetryableDefer(Exception):
    """Fetch should retry after a backoff — the worker re-queues the job
    instead of sleeping in the slot (#51). The delay is the caller's
    decision; the attempt counter travels with the job."""

    def __init__(self, delay_s: float) -> None:
        self.delay_s = delay_s
        super().__init__(f"defer retry {delay_s}s")


class RateLimitError(SpiderforgeError):
    """Internal rate-limiter misconfiguration."""


# --- extraction ------------------------------------------------------------- #


class ExtractionError(SpiderforgeError):
    """HTML could not be parsed or all strategies for a field failed."""


class PluginError(ExtractionError):
    """A site parser plugin raised or was misconfigured."""


# --- validation ------------------------------------------------------------- #


class ValidationError(SpiderforgeError):
    """Records failed their contract validation. Quarantine path, never retry."""


class DuplicateError(ValidationError):
    """The batch is a known duplicate."""


# --- storage ---------------------------------------------------------------- #


class StorageError(SpiderforgeError):
    """Persistence failure — retryable at the pipeline level with backoff."""
