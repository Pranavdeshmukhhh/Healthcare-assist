"""
OpenTelemetry tracing & W3C traceparent propagation + structured JSON logging.

Works out-of-the-box with zero external collector (in-process SDK TracerProvider)
and optionally wires OTLP/HTTP export when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
Never logs PHI.
"""
from __future__ import annotations

import datetime
import json
import logging
import re
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from typing import Any

from app.config import settings
from app.services.tenant_context import get_current_org_id

try:
    from opentelemetry import trace as otel_trace
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

    _HAS_OTEL = True
except Exception:  # pragma: no cover - fallback when OTel not installed
    _HAS_OTEL = False

_TRACEPARENT_RE = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-[0-9a-f]{2}$")

_trace_id_var: ContextVar[str | None] = ContextVar("clinic_trace_id", default=None)
_traceparent_var: ContextVar[str | None] = ContextVar("clinic_traceparent", default=None)
_request_id_var: ContextVar[str | None] = ContextVar("clinic_request_id", default=None)

_PROVIDER: Any = None
_TRACER: Any = None
_PROPAGATOR: Any = None
_OTLP_WIRED = False

if _HAS_OTEL:
    _PROVIDER = TracerProvider(resource=Resource.create({"service.name": "family-clinic-assistant"}))
    otel_trace.set_tracer_provider(_PROVIDER)
    _TRACER = otel_trace.get_tracer("family-clinic-assistant")
    _PROPAGATOR = TraceContextTextMapPropagator()


def configure_otlp_exporter(
    endpoint: str | None = None,
    *,
    provider: Any = None,
) -> bool:
    """
    Register a `BatchSpanProcessor(OTLPSpanExporter(...))` when an endpoint is configured.
    Returns True if wired, False when endpoint is empty (zero-network local/test no-op).
    """
    global _OTLP_WIRED
    ep = (settings.OTEL_EXPORTER_OTLP_ENDPOINT if endpoint is None else endpoint).strip()
    if not ep or not _HAS_OTEL:
        return False

    target_provider = provider if provider is not None else _PROVIDER
    if target_provider is None:  # pragma: no cover
        return False
    if provider is None and _OTLP_WIRED:
        return True

    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    exporter = OTLPSpanExporter(endpoint=ep)
    target_provider.add_span_processor(BatchSpanProcessor(exporter))
    if provider is None:
        _OTLP_WIRED = True
    return True


configure_otlp_exporter()


def get_trace_id() -> str | None:
    return _trace_id_var.get()


def get_traceparent() -> str | None:
    return _traceparent_var.get()


def get_request_id() -> str | None:
    return _request_id_var.get()


@contextmanager
def start_request_trace(
    headers: Mapping[str, str],
    request_id: str,
    span_name: str = "http.request",
) -> Iterator[tuple[str, str]]:
    """
    Start the root OpenTelemetry span FIRST, then yield `(trace_id, traceparent)` read
    directly from the active span context so response headers, logs, and outbox rows
    share a single authoritative ID even when inbound `traceparent` is absent.
    """
    raw_tp = (headers.get("traceparent") or headers.get("Traceparent") or "").strip().lower()
    if _HAS_OTEL and _TRACER is not None and _PROPAGATOR is not None:
        carrier = {"traceparent": raw_tp} if _TRACEPARENT_RE.match(raw_tp) else {}
        parent_ctx = _PROPAGATOR.extract(carrier=carrier)
        with _TRACER.start_as_current_span(span_name, context=parent_ctx) as span:
            sc = span.get_span_context()
            tid = f"{sc.trace_id:032x}"
            out_carrier: dict[str, str] = {}
            _PROPAGATOR.inject(out_carrier)
            tp = out_carrier.get("traceparent", f"00-{tid}-{sc.span_id:016x}-01")
            t_tok = _trace_id_var.set(tid)
            tp_tok = _traceparent_var.set(tp)
            r_tok = _request_id_var.set(request_id)
            try:
                yield tid, tp
            finally:
                _request_id_var.reset(r_tok)
                _traceparent_var.reset(tp_tok)
                _trace_id_var.reset(t_tok)
        return

    m = _TRACEPARENT_RE.match(raw_tp)  # pragma: no cover
    tid = m.group(1) if m else uuid.uuid4().hex  # pragma: no cover
    tp = raw_tp if m else f"00-{tid}-{uuid.uuid4().hex[:16]}-01"  # pragma: no cover
    with bind_trace_context(trace_id=tid, traceparent=tp, request_id=request_id):  # pragma: no cover
        yield tid, tp  # pragma: no cover


@contextmanager
def bind_trace_context(
    *,
    trace_id: str | None = None,
    traceparent: str | None = None,
    request_id: str | None = None,
    span_name: str = "outbox.process",
) -> Iterator[None]:
    """Bind persisted `trace_id` / W3C `traceparent` across async worker execution and logs."""
    tp_clean = (traceparent or "").strip().lower()
    m = _TRACEPARENT_RE.match(tp_clean)
    effective_tid = (trace_id or "").strip().lower() or (m.group(1) if m else uuid.uuid4().hex)
    effective_tp = tp_clean if m else f"00-{effective_tid}-{uuid.uuid4().hex[:16]}-01"

    t_tok = _trace_id_var.set(effective_tid)
    tp_tok = _traceparent_var.set(effective_tp)
    r_tok = _request_id_var.set(request_id)
    try:
        if _HAS_OTEL and _TRACER is not None and _PROPAGATOR is not None:
            parent_ctx = _PROPAGATOR.extract(carrier={"traceparent": effective_tp})
            with _TRACER.start_as_current_span(span_name, context=parent_ctx):
                yield
        else:  # pragma: no cover
            with nullcontext():
                yield
    finally:
        _request_id_var.reset(r_tok)
        _traceparent_var.reset(tp_tok)
        _trace_id_var.reset(t_tok)


class StructuredJsonFormatter(logging.Formatter):
    """Emit structured JSON logs embedding `trace_id`, `request_id`, and `organization_id`."""

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.datetime.now(datetime.UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
            "trace_id": get_trace_id(),
            "request_id": get_request_id(),
            "organization_id": get_current_org_id(),
        }
        if record.exc_info and record.exc_info[0] is not None:
            payload["exc_type"] = record.exc_info[0].__name__
        return json.dumps(payload, ensure_ascii=False)
