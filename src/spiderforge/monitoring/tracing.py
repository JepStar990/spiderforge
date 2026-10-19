"""OpenTelemetry setup and span helpers.

Enabled via SPIDERFORGE_OTEL_ENABLED=true. Traces one URL's journey:
fetch -> extract -> validate -> store, each stage a span with site/url
attributes, exported via OTLP (collector -> Grafana/Jaeger/ELK APM).
The httpx layer is auto-instrumented.
"""

from __future__ import annotations

import contextlib
from collections.abc import AsyncIterator
from typing import Any

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

tracer = trace.get_tracer("spiderforge")


def setup_tracing(endpoint: str, service_name: str = "spiderforge") -> None:
    provider = TracerProvider(
        resource=Resource.create({"service.name": service_name})
    )
    provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=True))
    )
    trace.set_tracer_provider(provider)
    HTTPXClientInstrumentor().instrument()


@contextlib.asynccontextmanager
async def trace_span(
    name: str, *, site: str | None = None, url: str | None = None
) -> AsyncIterator[None]:
    """One pipeline-stage span."""
    attributes: dict[str, Any] = {}
    if site:
        attributes["spiderforge.site"] = site
    if url:
        attributes["spiderforge.url"] = url
    with tracer.start_as_current_span(name, attributes=attributes):
        yield
