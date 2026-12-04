"""Tests for non-blocking AsyncGroq, Hindsight reflect() resilience, and tamper-evident audit chain."""
from __future__ import annotations

import asyncio
import pathlib
import subprocess
import sys
from types import SimpleNamespace

import pytest
from sqlalchemy import update

from app.infrastructure.database import dispose_all_engines, run_migrations
from app.infrastructure.models import AuditLogModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.integrations.base import ProviderTimeout
from app.integrations.groq_provider import GroqLLMProvider
from app.integrations.hindsight_provider import HindsightMemoryProvider
from app.services.audit import verify_audit_chain


@pytest.mark.asyncio
async def test_groq_achat_is_non_blocking_and_uses_async_sleep(monkeypatch):
    provider = GroqLLMProvider(timeout_s=2.0, max_concurrency=4)
    attempts = 0
    sleep_calls: list[float] = []
    real_sleep = asyncio.sleep

    async def fake_async_sleep(delay: float) -> None:
        sleep_calls.append(delay)
        await real_sleep(0)

    def forbidden_sync_sleep(_secs: float) -> None:
        raise AssertionError("Sync time.sleep() must not be called in async retry path")

    monkeypatch.setattr("app.integrations.base.asyncio.sleep", fake_async_sleep)
    monkeypatch.setattr("app.integrations.base.time.sleep", forbidden_sync_sleep)

    class _FakeCompletions:
        async def create(self, **_kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise TimeoutError("transient timeout")
            await real_sleep(0.01)
            return SimpleNamespace(
                choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok": true}'))]
            )

    provider._async_client = SimpleNamespace(
        chat=SimpleNamespace(completions=_FakeCompletions())
    )  # type: ignore[assignment]

    # Run a background asyncio ticker concurrently to prove the event loop stays responsive
    ticks = 0

    async def _ticker() -> None:
        nonlocal ticks
        for _ in range(5):
            ticks += 1
            await real_sleep(0.002)

    out, _ = await asyncio.gather(provider.achat("sys", "usr"), _ticker())
    assert out == '{"ok": true}'
    assert attempts == 2
    assert len(sleep_calls) == 1
    assert ticks == 5


@pytest.mark.asyncio
async def test_hindsight_reflect_enforces_timeout_retries_and_preserves_404(monkeypatch):
    provider = HindsightMemoryProvider(timeout_s=0.05)
    monkeypatch.setattr("app.integrations.hindsight_provider.settings.HINDSIGHT_API_KEY", "test-key")
    real_sleep = asyncio.sleep

    async def fast_sleep(_delay: float) -> None:
        return None

    monkeypatch.setattr("app.integrations.base.asyncio.sleep", fast_sleep)

    # 1. Transient failure retried and succeeds on attempt 2
    calls = 0

    class _FlakyClient:
        async def areflect(self, **_kwargs):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise TimeoutError("timed out")
            return SimpleNamespace(text="Risk summary OK")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(provider, "_client", lambda: _FlakyClient())  # type: ignore[method-assign]
    summary = await provider.reflect("p_ref_1", "risk")
    assert summary == "Risk summary OK"
    assert calls == 2

    # 2. Timeout exceeds timeout_s -> raises ProviderTimeout after retries
    class _SlowClient:
        async def areflect(self, **_kwargs):
            await real_sleep(0.5)
            return SimpleNamespace(text="never")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(provider, "_client", lambda: _SlowClient())  # type: ignore[method-assign]
    with pytest.raises(ProviderTimeout):
        await provider.reflect("p_ref_1", "risk")

    # 3. 404 is passed through immediately without retrying or tripping breaker
    provider.breaker.reset()
    not_found_calls = 0

    class _NotFoundClient:
        async def areflect(self, **_kwargs):
            nonlocal not_found_calls
            not_found_calls += 1
            raise RuntimeError("404 Bank not found")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(provider, "_client", lambda: _NotFoundClient())  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="404"):
        await provider.reflect("p_missing", "risk")
    assert not_found_calls == 1
    assert provider.breaker.state == "closed"


def test_audit_hash_chain_valid_and_cli_detects_tampering(tmp_path):
    ok, count, msg = verify_audit_chain()
    assert ok is True, msg
    assert count >= 1

    isolated_db = tmp_path / "audit_tamper.db"
    db_url = f"sqlite:///{isolated_db}"
    try:
        run_migrations(url=db_url)
        with UnitOfWork(immediate_write=True, db_url=db_url) as uow:
            uow.add_audit(
                actor="doctor_demo",
                role="doctor",
                action="visit_created",
                entity="prescription",
                entity_id="rx_a1",
                details={"medicine": "Paracetamol 500mg"},
            )
            uow.add_audit(
                actor="pharmacist_demo",
                role="pharmacist",
                action="prescription_dispensed",
                entity="prescription",
                entity_id="rx_a1",
                details={"remaining_stock": 59},
            )
            uow.commit()

        ok_clean, n_clean, _ = verify_audit_chain(db_url=db_url)
        assert ok_clean is True and n_clean == 2

        repo_root = pathlib.Path(__file__).resolve().parent.parent
        res_clean = subprocess.run(
            [sys.executable, "scripts/verify_audit.py", "--db-path", str(isolated_db)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_clean.returncode == 0
        assert "OK: verified 2 audit log entries" in res_clean.stdout

        # Tamper with row #1 details_json directly in SQLite
        with UnitOfWork(immediate_write=True, db_url=db_url) as uow:
            first = uow.session.query(AuditLogModel).order_by(AuditLogModel.id.asc()).first()
            assert first is not None
            uow.session.execute(
                update(AuditLogModel)
                .where(AuditLogModel.id == first.id)
                .values(details_json='{"medicine":"Amoxicillin 500mg"}')
            )
            uow.commit()

        ok_tampered, _, msg_tampered = verify_audit_chain(db_url=db_url)
        assert ok_tampered is False
        assert "tampered" in msg_tampered.lower()

        res_tampered = subprocess.run(
            [sys.executable, "scripts/verify_audit.py", "--db-path", str(isolated_db)],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            check=False,
        )
        assert res_tampered.returncode == 1
        assert "tampered" in res_tampered.stdout.lower()
    finally:
        dispose_all_engines()


def test_migration_0002_backfills_historical_audit_hash_chain(tmp_path):
    from alembic import command as alembic_command
    from alembic.config import Config as AlembicConfig
    from sqlalchemy import text

    from app.infrastructure.database import get_engine

    repo_root = pathlib.Path(__file__).resolve().parent.parent
    hist_db = tmp_path / "historical_audit.db"
    db_url = f"sqlite:///{hist_db}"

    cfg = AlembicConfig(str(repo_root / "alembic.ini"))
    cfg.set_main_option("script_location", str(repo_root / "migrations"))
    cfg.attributes["skip_logging_config"] = True

    try:
        engine = get_engine(db_url)
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            alembic_command.upgrade(cfg, "0001_initial_schema")
            conn.execute(
                text(
                    "INSERT INTO audit_log (timestamp, actor, role, action, entity, entity_id, details_json) "
                    "VALUES (:ts, :actor, :role, :action, :ent, :eid, :det)"
                ),
                [
                    {
                        "ts": "2026-01-01T00:00:00+00:00",
                        "actor": "doctor_demo",
                        "role": "doctor",
                        "action": "visit_created",
                        "ent": "prescription",
                        "eid": "rx_hist_1",
                        "det": '{"medicine":"Paracetamol 500mg"}',
                    },
                    {
                        "ts": "2026-01-01T00:01:00+00:00",
                        "actor": "pharmacist_demo",
                        "role": "pharmacist",
                        "action": "prescription_dispensed",
                        "ent": "prescription",
                        "eid": "rx_hist_1",
                        "det": None,
                    },
                ],
            )

        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            alembic_command.upgrade(cfg, "head")

        ok, count, msg = verify_audit_chain(db_url=db_url)
        assert ok is True, msg
        assert count == 2
        with UnitOfWork(db_url=db_url) as uow:
            rows = uow.session.query(AuditLogModel).order_by(AuditLogModel.id.asc()).all()
        assert len(rows) == 2
        assert rows[0].prev_hash == "0" * 64
        assert rows[1].prev_hash == rows[0].event_hash
        assert len(rows[1].event_hash) == 64
    finally:
        dispose_all_engines()


def test_request_without_inbound_traceparent_correlates_header_log_and_outbox(client, doctor_headers):
    import io
    import json
    import logging

    from app.services.tracing import StructuredJsonFormatter

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(StructuredJsonFormatter())
    clinic_logger = logging.getLogger("clinic")
    prev_level = clinic_logger.level
    clinic_logger.setLevel(logging.INFO)
    clinic_logger.addHandler(handler)
    try:
        # Deliberately omit any inbound `traceparent` header
        resp = client.post(
            "/doctor/visit",
            json={"patient_id": "trace_no_hdr_p1", "symptoms": "fever", "use_memory": True},
            headers=doctor_headers,
        )
    finally:
        clinic_logger.removeHandler(handler)
        clinic_logger.setLevel(prev_level)

    assert resp.status_code == 200
    header_tid = resp.headers.get("X-Trace-ID")
    header_tp = resp.headers.get("traceparent")
    assert header_tid is not None and len(header_tid) == 32
    assert header_tp is not None and header_tp.startswith(f"00-{header_tid}-")

    rx_id = resp.json()["prescription"]["prescription_id"]
    with UnitOfWork() as uow:
        events = uow.outbox.list_by_aggregate(rx_id)
    assert len(events) == 1
    assert events[0]["trace_id"] == header_tid
    assert events[0]["traceparent"] == header_tp

    log_records = [
        json.loads(line)
        for line in buf.getvalue().splitlines()
        if line.strip().startswith("{")
    ]
    assert log_records, "Expected structured JSON log emitted during request"
    assert all(rec["trace_id"] == header_tid for rec in log_records)


def test_otlp_exporter_noop_when_unconfigured_and_wires_batch_processor():
    from app.services.tracing import configure_otlp_exporter

    assert configure_otlp_exporter("") is False

    processors: list[object] = []

    class _FakeProvider:
        def add_span_processor(self, proc: object) -> None:
            processors.append(proc)

    wired = configure_otlp_exporter("http://127.0.0.1:4318/v1/traces", provider=_FakeProvider())
    assert wired is True
    assert len(processors) == 1
    assert processors[0].__class__.__name__ == "BatchSpanProcessor"
    # Cleanly shut down the test BatchSpanProcessor thread
    shutdown = getattr(processors[0], "shutdown", None)
    if callable(shutdown):
        shutdown()
