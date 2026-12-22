"""Structured JSON logging via structlog, with per-job correlation IDs.

Every log line carries a correlation_id so a single URL's journey
(queue -> fetch -> parse -> validate -> store) can be traced across
the whole stack in ELK.
"""

from __future__ import annotations

import logging
import sys
import uuid
from typing import cast

import structlog
from structlog.contextvars import bind_contextvars, clear_contextvars

_LOG_LEVELS = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


def setup_logging(level: str = "INFO") -> None:
    """Configure structlog once at process start. JSON to stdout (ELK
    collects via filebeat/logstash in production)."""
    log_level = _LOG_LEVELS.get(level.upper(), logging.INFO)
    logging.basicConfig(format="%(message)s", stream=sys.stdout, level=log_level)

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.processors.add_log_level,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.PrintLoggerFactory(),
        cache_logger_on_first_use=True,
    )
    # Force stdlib loggers through structlog so httpx/sqlalchemy noise
    # arrives in the same JSON stream.
    structlog.stdlib.recreate_defaults(log_level=log_level)


def get_logger(name: str = "spiderforge") -> structlog.stdlib.BoundLogger:
    return cast("structlog.stdlib.BoundLogger", structlog.get_logger(name))


def bind_job(site_slug: str, url: str) -> None:
    """Bind per-job context (correlation id, site, url) to the current task."""
    bind_contextvars(
        site=site_slug,
        url=url,
        correlation_id=uuid.uuid4().hex[:12],
    )


def bind_worker(name: str) -> None:
    """Bind the machine identity for the process lifetime (issue #79: two
    nodes' logs must be distinguishable)."""
    bind_contextvars(worker=name)


def clear_job() -> None:
    clear_contextvars()
