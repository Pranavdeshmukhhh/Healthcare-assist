"""
In-process Prometheus text-exposition metrics with histogram buckets & low-cardinality labels.

Designed for single-worker deployments (e.g., 1 uvicorn process per container);
multi-worker deployments should scrape per-pod or use prometheus_client multiprocess mode.
NEVER include `patient_id`, PHI, or secrets in any metric label.
"""
from __future__ import annotations

import threading

_LOCK = threading.Lock()
_ALLOWED_LOOKUP_SOURCES = frozenset(
    {"local_kb", "openfda_rxnorm", "openfda", "rxnorm", "unavailable"}
)
_DURATION_BUCKETS: tuple[float, ...] = (
    0.005,
    0.01,
    0.025,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
)

_requests_total: dict[tuple[str, str, str], int] = {}
_safety_blocks_total: int = 0
_drug_lookup_total: dict[str, int] = {}
_dispense_conflicts_total: int = 0
_outbox_retry_total: int = 0
_outbox_dead_letter_total: int = 0
_llm_provider_errors_total: int = 0
_outbox_pending_events: int = 0

_duration_bucket_counts: dict[float, int] = {b: 0 for b in _DURATION_BUCKETS}
_duration_seconds_sum: float = 0.0
_duration_seconds_count: int = 0


def _esc(val: str) -> str:
    return val.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "")


def record_request(method: str, route: str, status_code: int, duration_ms: float) -> None:
    """Record one HTTP request with bounded labels and Prometheus duration histogram buckets."""
    status_class = f"{status_code // 100}xx"
    key = (method.upper(), route or "unmatched", status_class)
    dur_s = max(0.0, float(duration_ms) / 1000.0)
    with _LOCK:
        _requests_total[key] = _requests_total.get(key, 0) + 1
        global _duration_seconds_sum, _duration_seconds_count
        _duration_seconds_sum += dur_s
        _duration_seconds_count += 1
        for bound in _DURATION_BUCKETS:
            if dur_s <= bound:
                _duration_bucket_counts[bound] += 1


def record_safety_block() -> None:
    """Increment total count of safety-engine HTTP 409 blocks."""
    global _safety_blocks_total
    with _LOCK:
        _safety_blocks_total += 1


def record_dispense_conflict() -> None:
    """Increment total count of HTTP 409 dispense conflicts (stock, state, idempotency)."""
    global _dispense_conflicts_total
    with _LOCK:
        _dispense_conflicts_total += 1


def record_outbox_retry() -> None:
    """Increment total outbox delivery retry count."""
    global _outbox_retry_total
    with _LOCK:
        _outbox_retry_total += 1


def record_outbox_dead_letter() -> None:
    """Increment total outbox events moved to dead_letter."""
    global _outbox_dead_letter_total
    with _LOCK:
        _outbox_dead_letter_total += 1


def record_llm_provider_error() -> None:
    """Increment total Groq LLM provider error/timeout count."""
    global _llm_provider_errors_total
    with _LOCK:
        _llm_provider_errors_total += 1


def set_outbox_pending_events(count: int) -> None:
    """Update gauge of currently pending outbox events."""
    global _outbox_pending_events
    with _LOCK:
        _outbox_pending_events = max(0, int(count))


def record_drug_lookup(source: str) -> None:
    """Increment drug lookup counter by bounded source label."""
    bounded = source if source in _ALLOWED_LOOKUP_SOURCES else "other"
    with _LOCK:
        _drug_lookup_total[bounded] = _drug_lookup_total.get(bounded, 0) + 1


def render_prometheus() -> str:
    """Render all metrics in Prometheus 0.0.4 text exposition format."""
    with _LOCK:
        req_items = sorted(_requests_total.items())
        safety_blocks = _safety_blocks_total
        dispense_conflicts = _dispense_conflicts_total
        outbox_retries = _outbox_retry_total
        outbox_dlq = _outbox_dead_letter_total
        outbox_pending = _outbox_pending_events
        llm_errors = _llm_provider_errors_total
        lookup_items = sorted(_drug_lookup_total.items())
        buckets = dict(_duration_bucket_counts)
        dur_sum = _duration_seconds_sum
        dur_count = _duration_seconds_count

    lines = [
        "# HELP clinic_requests_total Total HTTP requests by method, route template, and status class.",
        "# TYPE clinic_requests_total counter",
    ]
    for (method, route, status_class), count in req_items:
        lines.append(
            f'clinic_requests_total{{method="{_esc(method)}",route="{_esc(route)}",status_class="{_esc(status_class)}"}} {count}'
        )

    lines.extend([
        "# HELP clinic_safety_blocks_total Total contraindicated prescriptions or substitutions blocked by the safety engine.",
        "# TYPE clinic_safety_blocks_total counter",
        f"clinic_safety_blocks_total {safety_blocks}",
        "# HELP dispense_conflicts_total Total pharmacy dispense HTTP 409 conflicts (out-of-stock, state, or idempotency mismatch).",
        "# TYPE dispense_conflicts_total counter",
        f"dispense_conflicts_total {dispense_conflicts}",
        "# HELP outbox_pending_events Current number of pending transactional outbox events.",
        "# TYPE outbox_pending_events gauge",
        f"outbox_pending_events {outbox_pending}",
        "# HELP outbox_retry_total Total outbox delivery attempts scheduled for retry.",
        "# TYPE outbox_retry_total counter",
        f"outbox_retry_total {outbox_retries}",
        "# HELP outbox_dead_letter_total Total outbox events moved to dead_letter after max retries.",
        "# TYPE outbox_dead_letter_total counter",
        f"outbox_dead_letter_total {outbox_dlq}",
        "# HELP llm_provider_errors_total Total external LLM provider errors before deterministic fallback.",
        "# TYPE llm_provider_errors_total counter",
        f"llm_provider_errors_total {llm_errors}",
        "# HELP clinic_drug_lookup_total Total drug lookups by resolution source.",
        "# TYPE clinic_drug_lookup_total counter",
    ])
    for source, count in lookup_items:
        lines.append(f'clinic_drug_lookup_total{{source="{_esc(source)}"}} {count}')

    lines.extend([
        "# HELP clinic_request_duration_seconds HTTP request duration histogram in seconds.",
        "# TYPE clinic_request_duration_seconds histogram",
    ])
    for bound in _DURATION_BUCKETS:
        lines.append(
            f'clinic_request_duration_seconds_bucket{{le="{bound:g}"}} {buckets[bound]}'
        )
    lines.extend([
        f'clinic_request_duration_seconds_bucket{{le="+Inf"}} {dur_count}',
        f"clinic_request_duration_seconds_sum {dur_sum:.6f}",
        f"clinic_request_duration_seconds_count {dur_count}",
        "",
    ])
    return "\n".join(lines)
