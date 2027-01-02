"""Optional OpenTelemetry instrumentation (no-op unless ``opentelemetry-api`` is installed).

Exports via ``ORG_ATLAS_TELEMETRY_EXPORTER``:
  - ``azure_monitor``: Application Insights through ``azure-monitor-opentelemetry``
  - ``otlp``: any OTLP/HTTP collector (configure with standard ``OTEL_EXPORTER_OTLP_*`` env vars)
"""

from __future__ import annotations

import functools
import logging
import os
import time
from collections.abc import Callable
from typing import Any, ParamSpec, TypeVar

from org_atlas import __version__
from org_atlas.config import Settings

metrics: Any = None
trace: Any = None
try:
    from opentelemetry import metrics as _otel_metrics
    from opentelemetry import trace as _otel_trace
    from opentelemetry.trace import Status, StatusCode

    metrics = _otel_metrics
    trace = _otel_trace
except ImportError:  # pragma: no cover - exercised when the extra is not installed
    pass

_LOGGER = logging.getLogger(__name__)
_SCOPE = "org_atlas"
_configured = False
P = ParamSpec("P")
R = TypeVar("R")


def configure_telemetry(settings: Settings) -> bool:
    """Install the configured exporter once per process. Returns True when active."""
    global _configured
    exporter = (settings.telemetry_exporter or "none").lower()
    if exporter == "none" or _configured:
        return _configured
    os.environ.setdefault("OTEL_SERVICE_NAME", "org-atlas")
    try:
        if exporter == "azure_monitor":
            from azure.monitor.opentelemetry import configure_azure_monitor

            kwargs = {}
            if settings.applicationinsights_connection_string:
                kwargs["connection_string"] = settings.applicationinsights_connection_string
            configure_azure_monitor(**kwargs)
        elif exporter == "otlp":
            assert trace is not None and metrics is not None
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            resource = Resource.create()
            tracer_provider = TracerProvider(resource=resource)
            tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            trace.set_tracer_provider(tracer_provider)
            metrics.set_meter_provider(
                MeterProvider(
                    resource=resource,
                    metric_readers=[PeriodicExportingMetricReader(OTLPMetricExporter())],
                )
            )
        else:
            raise ValueError(f"Unknown ORG_ATLAS_TELEMETRY_EXPORTER: {exporter!r}")
    except ImportError as exc:
        extra = "azure-monitor" if exporter == "azure_monitor" else "otel"
        raise RuntimeError(f'Telemetry exporter {exporter!r} requires: pip install "org-atlas[{extra}]"') from exc
    _configured = True
    _LOGGER.info("Org Atlas telemetry exporting via %s", exporter)
    return True


def _meter():
    return metrics.get_meter(_SCOPE, __version__) if metrics else None


def _tracer():
    return trace.get_tracer(_SCOPE, __version__) if trace else None


@functools.cache
def _instrument(kind: str, name: str, description: str, unit: str = "") -> Any:
    meter = _meter()
    if meter is None:
        return None
    factory = meter.create_histogram if kind == "histogram" else meter.create_counter
    return factory(name, unit=unit, description=description)


def instrument_tool(fn: Callable[P, R]) -> Callable[P, R]:
    """Wrap an MCP tool with a span and ``org_atlas.mcp.tool.duration`` (ms) histogram."""
    if trace is None:
        return fn
    tool = getattr(fn, "__name__", "<tool>")

    @functools.wraps(fn)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
        start = time.perf_counter()
        outcome = "ok"
        with _tracer().start_as_current_span(f"mcp.tool {tool}") as span:
            span.set_attribute("org_atlas.tool", tool)
            try:
                return fn(*args, **kwargs)
            except Exception as exc:
                outcome = "error"
                span.record_exception(exc)
                span.set_status(Status(StatusCode.ERROR))
                raise
            finally:
                _instrument(
                    "histogram", "org_atlas.mcp.tool.duration", "MCP tool latency", "ms"
                ).record((time.perf_counter() - start) * 1000.0, {"tool": tool, "outcome": outcome})

    return wrapper


def record_auth_failure(provider: str, reason: str) -> None:
    counter = _instrument("counter", "org_atlas.auth.failures", "Rejected authentication attempts")
    if counter:
        counter.add(1, {"provider": provider, "reason": reason})


def record_index_error(search_provider: str, operation: str) -> None:
    """Count failures writing to the search index after the store write succeeded."""
    counter = _instrument(
        "counter",
        "org_atlas.search.sync_errors",
        "Store/search dual-write failures (store updated, index not)",
    )
    if counter:
        counter.add(1, {"search_provider": search_provider, "operation": operation})
