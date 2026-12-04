"""Tests for GET /health — public endpoint, no auth required."""


def test_health_returns_200(client):
    resp = client.get("/health")
    assert resp.status_code == 200


def test_health_schema(client):
    data = client.get("/health").json()
    assert data["status"] == "ok"
    assert isinstance(data["demo_mode"], bool)
    assert "integrations" in data
    for key in ("hindsight", "groq", "telegram"):
        assert key in data["integrations"]
        assert isinstance(data["integrations"][key], bool)


def test_health_demo_mode_integrations(client):
    """In DEMO_MODE with no keys, all integrations must report False."""
    data = client.get("/health").json()
    assert data["demo_mode"] is True
    assert data["integrations"]["hindsight"] is False
    assert data["integrations"]["telegram"] is False


def test_health_no_secrets_in_response(client):
    raw = client.get("/health").text
    for bad in ("api_key", "token", "secret", "password"):
        assert bad not in raw.lower(), f"Sensitive field '{bad}' found in /health response"


def test_health_requires_no_auth(client):
    """Health must work without any Authorization header."""
    resp = client.get("/health")
    assert resp.status_code == 200


def test_livez_returns_alive(client):
    resp = client.get("/livez")
    assert resp.status_code == 200
    assert resp.json()["status"] == "alive"


def test_readyz_returns_ready(client):
    resp = client.get("/readyz")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ready"
    assert data["checks"]["database"] is True
    assert data["checks"]["drug_kb"] is True
    assert data["checks"]["kb_drugs"] > 0


def test_readyz_returns_503_when_kb_empty(client, monkeypatch):
    monkeypatch.setattr("app.routers.health.kb_drug_count", lambda: 0)
    resp = client.get("/readyz")
    assert resp.status_code == 503
    assert resp.json()["status"] == "not_ready"


def test_security_headers_and_request_id(client):
    # Auto-generated UUID4 X-Request-ID + strict JSON API CSP
    r1 = client.get("/health")
    assert r1.headers.get("X-Request-ID")
    assert r1.headers.get("X-Content-Type-Options") == "nosniff"
    assert r1.headers.get("X-Frame-Options") == "DENY"
    assert r1.headers.get("Referrer-Policy") == "no-referrer"
    assert r1.headers.get("Content-Security-Policy") == "default-src 'none'; frame-ancestors 'none'"

    # Valid inbound X-Request-ID is echoed cleanly
    r2 = client.get("/health", headers={"X-Request-ID": "req-abc_123.45"})
    assert r2.headers.get("X-Request-ID") == "req-abc_123.45"

    # Unsafe inbound X-Request-ID (spaces / injection chars) is replaced
    r3 = client.get("/health", headers={"X-Request-ID": "bad id; <script>"})
    assert r3.headers.get("X-Request-ID") != "bad id; <script>"

    # Swagger /docs and UI routes are NOT blocked by default-src 'none'
    docs = client.get("/docs")
    assert docs.status_code == 200
    assert "default-src 'none'" not in docs.headers.get("Content-Security-Policy", "")
    assert "cdn.jsdelivr.net" in docs.headers.get("Content-Security-Policy", "")

    for ui_path in ("/", "/doctor-page", "/pharmacy-page"):
        ui = client.get(ui_path)
        assert ui.status_code == 200
        csp = ui.headers.get("Content-Security-Policy", "")
        assert "default-src 'none'" not in csp
        assert "script-src 'self';" in csp
        assert "object-src 'none'" in csp


def test_metrics_prometheus_exposition(client, doctor_headers):
    # Trigger a lookup and a patient summary request so metric families are populated
    client.get("/medicines/lookup?name=amoxicillin", headers=doctor_headers)
    client.get("/patient/secret_phi_pat_999/summary", headers=doctor_headers)

    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "text/plain" in resp.headers.get("content-type", "")
    body = resp.text
    for metric in (
        "clinic_requests_total",
        "clinic_safety_blocks_total",
        "dispense_conflicts_total",
        "outbox_pending_events",
        "outbox_retry_total",
        "outbox_dead_letter_total",
        "llm_provider_errors_total",
        "clinic_drug_lookup_total",
        "clinic_request_duration_seconds_bucket",
        'clinic_request_duration_seconds_bucket{le="+Inf"}',
        "clinic_request_duration_seconds_sum",
        "clinic_request_duration_seconds_count",
    ):
        assert metric in body, f"Missing metric {metric}"
    assert 'patient_id="' not in body
    assert "secret_phi_pat_999" not in body


def test_trace_id_propagates_from_visit_to_outbox_and_worker_logs(
    client, doctor_headers, monkeypatch
):
    import asyncio
    import io
    import json
    import logging

    from sqlalchemy import select

    from app.infrastructure.models import OrganizationModel, OutboxEventModel
    from app.infrastructure.unit_of_work import UnitOfWork
    from app.services.tracing import StructuredJsonFormatter
    from app.workers.outbox_worker import OutboxWorker

    with UnitOfWork() as uow:
        org_ids = list(uow.session.scalars(select(OrganizationModel.id)).all())
    for oid in org_ids:
        with UnitOfWork(immediate_write=True, organization_id=oid) as uow:
            uow.session.query(OutboxEventModel).filter(
                OutboxEventModel.organization_id == oid
            ).delete()
            uow.commit()

    trace_id = "0af7651916cd43dd8448eb211c80319c"
    traceparent = f"00-{trace_id}-b7ad6b7169203331-01"

    resp = client.post(
        "/doctor/visit",
        json={"patient_id": "trace_prop_p1", "symptoms": "fever", "use_memory": True},
        headers={**doctor_headers, "traceparent": traceparent},
    )
    assert resp.status_code == 200
    assert resp.headers.get("X-Trace-ID") == trace_id
    rx_id = resp.json()["prescription"]["prescription_id"]

    with UnitOfWork() as uow:
        events = uow.outbox.list_by_aggregate(rx_id)
    assert len(events) == 1
    assert events[0]["trace_id"] == trace_id
    assert events[0]["traceparent"] is not None and trace_id in events[0]["traceparent"]

    async def fake_retain(_pid: str, _content: str, _ctx: str) -> None:
        return None

    monkeypatch.setattr("app.workers.outbox_worker.retain_patient", fake_retain)

    buf = io.StringIO()
    stream_handler = logging.StreamHandler(buf)
    stream_handler.setFormatter(StructuredJsonFormatter())
    worker_logger = logging.getLogger("clinic.outbox_worker")
    prev_level = worker_logger.level
    worker_logger.setLevel(logging.INFO)
    worker_logger.addHandler(stream_handler)
    try:
        worker = OutboxWorker(worker_id="trace-worker-1")
        processed = asyncio.run(worker.run_once())
    finally:
        worker_logger.removeHandler(stream_handler)
        worker_logger.setLevel(prev_level)
    assert processed == 1

    worker_records = [
        json.loads(line)
        for line in buf.getvalue().splitlines()
        if line.strip().startswith("{")
    ]
    delivered = [r for r in worker_records if "Outbox delivered" in r.get("msg", "")]
    assert delivered, "Expected worker delivery JSON log record"
    assert any(
        rec["trace_id"] == trace_id and rec["organization_id"] == "clinic_default"
        for rec in delivered
    )


def test_validate_for_startup_rejects_weak_jwt_secrets_and_accepts_strong_hex():
    import secrets

    import pytest

    from app.config import Settings, validate_for_startup

    for weak in (
        "change-me-in-production-local-dev-only",
        "local-dev-demo-only-not-for-production",
        "short",
        "",
        "my-SUPER-SECRET-key-that-is-over-32-chars-long",
        "your_example_placeholder_key_over_32_characters",
    ):
        cfg = Settings(
            _env_file=None,
            DEMO_MODE=False,
            HINDSIGHT_API_KEY="hs_live_test_key",
            JWT_SECRET=weak,
        )
        with pytest.raises(SystemExit):
            validate_for_startup(cfg)

    strong_cfg = Settings(
        _env_file=None,
        DEMO_MODE=False,
        HINDSIGHT_API_KEY="hs_live_test_key",
        JWT_SECRET=secrets.token_hex(32),
    )
    validate_for_startup(strong_cfg)  # must not raise

    demo_cfg = Settings(
        _env_file=None,
        DEMO_MODE=True,
        HINDSIGHT_API_KEY="",
        JWT_SECRET="local-dev-demo-only-not-for-production",
    )
    validate_for_startup(demo_cfg)
