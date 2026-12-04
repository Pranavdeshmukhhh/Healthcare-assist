"""
Multi-tenant organization isolation, JWT-bound scoping, Outbox context, and PostgreSQL RLS tests.
"""
from __future__ import annotations

import datetime
import json
import pathlib

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError

from app.config import Settings
from app.domain.prescription import PrescriptionStatus
from app.infrastructure.database import is_postgres
from app.infrastructure.models import (
    AuditLogModel,
    InventoryMovementModel,
    OrganizationModel,
    OutboxEventModel,
    PrescriptionItemModel,
    PrescriptionModel,
    UserModel,
)
from app.infrastructure.rls import RLS_TABLES, apply_rls_context, build_enable_rls_statements
from app.infrastructure.unit_of_work import UnitOfWork
from app.services.audit import verify_audit_chain
from app.services.auth import hash_password
from app.services.tenant_context import DEFAULT_ORG_ID, get_current_org_id
from app.workers.outbox_worker import OutboxWorker


def _seed_org_and_users(client, org_id: str, org_name: str, suffix: str) -> dict[str, dict[str, str]]:
    from app.db import ensure_organization

    ensure_organization(org_id, org_name)
    users = {
        "doctor": f"doc_{suffix}",
        "pharmacist": f"pharm_{suffix}",
        "owner": f"owner_{suffix}",
    }
    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        for role, uname in users.items():
            if uow.session.get(UserModel, uname) is None:
                uow.session.add(
                    UserModel(
                        username=uname,
                        organization_id=org_id,
                        password_hash=hash_password("tenantpass123"),
                        role=role,
                    )
                )
        uow.inventory.seed_if_missing(
            [
                ("Paracetamol 500mg", 20, 5),
                ("TenantScopedMed 10mg", 15, 3),
            ]
        )
        uow.commit()

    headers: dict[str, dict[str, str]] = {}
    for role, uname in users.items():
        r = client.post("/auth/login", json={"username": uname, "password": "tenantpass123"})
        assert r.status_code == 200, f"Login failed for {uname}: {r.text}"
        headers[role] = {"Authorization": f"Bearer {r.json()['access_token']}"}
    return headers


def test_cross_tenant_isolation_across_doctor_pharmacy_and_audit(client):
    org_a = _seed_org_and_users(client, "org_alpha", "Alpha Clinic", "alpha")
    org_b = _seed_org_and_users(client, "org_beta", "Beta Clinic", "beta")

    # Org B doctor creates & approves a prescription for Patient B in Org B
    visit_b = client.post(
        "/doctor/visit",
        json={
            "patient_id": "patient_beta_only",
            "symptoms": "fever",
            "use_memory": False,
            "patient_allergies": ["sulfa"],
        },
        headers=org_b["doctor"],
    )
    assert visit_b.status_code == 200
    rx_b_id = visit_b.json()["prescription"]["prescription_id"]

    app_b = client.post(
        "/doctor/approve",
        json={"prescription_id": rx_b_id, "medicine_name": "TenantScopedMed 10mg"},
        headers=org_b["doctor"],
    )
    assert app_b.status_code == 200

    # 1. Doctor A (Org A) requesting Patient B's summary or Rx B -> denied (404),
    #    and spoofing X-Organization-ID: org_beta MUST NOT grant access.
    spoof_hdrs = {**org_a["doctor"], "X-Organization-ID": "org_beta"}
    r_sum = client.get("/patient/patient_beta_only/summary", headers=spoof_hdrs)
    assert r_sum.status_code == 404

    r_sub = client.post("/doctor/submit", json={"prescription_id": rx_b_id}, headers=spoof_hdrs)
    assert r_sub.status_code == 404

    r_app = client.post("/doctor/approve", json={"prescription_id": rx_b_id}, headers=spoof_hdrs)
    assert r_app.status_code == 404

    r_rej = client.post("/doctor/reject", json={"prescription_id": rx_b_id}, headers=spoof_hdrs)
    assert r_rej.status_code == 404

    # 2. Pharmacist A (Org A) pending queue hides Rx B and dispensing Rx B -> denied (404), Org B stock untouched
    pending_a = client.get("/pharmacy/pending", headers=org_a["pharmacist"]).json()["pending"]
    assert all(p["prescription_id"] != rx_b_id for p in pending_a)

    with UnitOfWork(organization_id="org_beta") as uow:
        beta_qty_before = uow.inventory.get_item("TenantScopedMed 10mg")["quantity"]  # type: ignore[index]

    r_disp = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_b_id},
        headers={**org_a["pharmacist"], "X-Organization-ID": "org_beta"},
    )
    assert r_disp.status_code == 404

    with UnitOfWork(organization_id="org_beta") as uow:
        beta_qty_after = uow.inventory.get_item("TenantScopedMed 10mg")["quantity"]  # type: ignore[index]
        rx_b = uow.prescriptions.get_by_id(rx_b_id)
    assert beta_qty_after == beta_qty_before
    assert rx_b is not None and rx_b["status"] == PrescriptionStatus.APPROVED.value

    # 3. Owner A inspects /admin/audit -> sees ONLY org_alpha events, ZERO org_beta events
    audit_a = client.get("/admin/audit?page=1&page_size=200", headers=org_a["owner"]).json()
    assert audit_a["total"] >= 1
    assert all(item["organization_id"] == "org_alpha" for item in audit_a["items"])
    assert all(item["entity_id"] != rx_b_id for item in audit_a["items"])

    # Per-org audit hash chains validate cleanly across ALL organizations
    ok_all, _, msg_all = verify_audit_chain()
    assert ok_all is True, msg_all
    ok_a, _, msg_a = verify_audit_chain(organization_id="org_alpha")
    assert ok_a is True, msg_a
    ok_b, _, msg_b = verify_audit_chain(organization_id="org_beta")
    assert ok_b is True, msg_b


@pytest.mark.asyncio
async def test_outbox_worker_enforces_tenant_context_per_event_no_connection_leak(client, monkeypatch):
    _ = client
    from app.db import ensure_organization

    ensure_organization("org_worker_a", "Worker Org A")
    ensure_organization("org_worker_b", "Worker Org B")

    with UnitOfWork() as uow:
        all_orgs = list(uow.session.scalars(select(OrganizationModel.id)).all())
    for oid in all_orgs:
        with UnitOfWork(immediate_write=True, organization_id=oid) as uow:
            uow.session.query(OutboxEventModel).filter(
                OutboxEventModel.organization_id == oid
            ).delete()
            uow.commit()

    # Use IDENTICAL idempotency_key across org_worker_a and org_worker_b to prove composite uniqueness
    shared_idem = f"shared:retain:{datetime.datetime.now(datetime.UTC).timestamp()}"
    with UnitOfWork(immediate_write=True, organization_id="org_worker_a") as uow:
        ev_a = uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id="rx_wa_1",
            idempotency_key=shared_idem,
            payload={"patient_id": "org_worker_a:p1", "content": "A", "context": "doctor_visit"},
        )
        uow.commit()
    with UnitOfWork(immediate_write=True, organization_id="org_worker_b") as uow:
        ev_b = uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id="rx_wb_1",
            idempotency_key=shared_idem,
            payload={"patient_id": "org_worker_b:p1", "content": "B", "context": "doctor_visit"},
        )
        uow.commit()

    seen_contexts: list[tuple[str, str]] = []

    async def fake_retain(pid: str, _content: str, _ctx: str) -> None:
        # Capture active ContextVar `get_current_org_id()` at external call time
        seen_contexts.append((pid, get_current_org_id()))

    monkeypatch.setattr("app.workers.outbox_worker.retain_patient", fake_retain)

    worker = OutboxWorker(worker_id="tenant-worker-1", max_retries=2)
    processed = await worker.run_once(batch_size=5)
    assert processed == 2
    assert seen_contexts == [
        ("org_worker_a:p1", "org_worker_a"),
        ("org_worker_b:p1", "org_worker_b"),
    ]
    # Outside worker loop, ContextVar must reset to DEFAULT_ORG_ID (never leak last processed tenant)
    assert get_current_org_id() == DEFAULT_ORG_ID

    with UnitOfWork(organization_id="org_worker_a") as uow:
        ra = uow.session.get(OutboxEventModel, ev_a)
        assert ra is not None and ra.status == "processed" and ra.organization_id == "org_worker_a"
    with UnitOfWork(organization_id="org_worker_b") as uow:
        rb = uow.session.get(OutboxEventModel, ev_b)
        assert rb is not None and rb.status == "processed" and rb.organization_id == "org_worker_b"

    with UnitOfWork(organization_id="org_alpha") as uow:
        # Audit table must also preserve per-org row integrity
        a_rows = (
            uow.session.query(AuditLogModel)
            .filter(AuditLogModel.organization_id == "org_alpha")
            .all()
        )
        assert all(json.loads(r.details_json)["patient_id"] != "patient_beta_only" for r in a_rows if r.details_json and "patient_id" in r.details_json)


def test_rls_policy_definitions_cover_all_tenant_tables():
    assert set(RLS_TABLES) == {
        "users",
        "patient_profiles",
        "prescriptions",
        "prescription_items",
        "inventory",
        "inventory_movements",
        "idempotency_keys",
        "audit_log",
        "outbox_events",
        "notification_dedup",
    }
    for tbl in RLS_TABLES:
        stmts = build_enable_rls_statements(tbl)
        joined = " ".join(stmts)
        assert "ENABLE ROW LEVEL SECURITY" in joined
        assert "FORCE ROW LEVEL SECURITY" in joined
        assert "app.rls_bypass" not in joined
        assert "NULLIF(current_setting('app.current_org_id', true), '')" in joined

    roles_bytes = (
        pathlib.Path(__file__).resolve().parent.parent / "deployment" / "postgres" / "init-roles.sh"
    ).read_bytes()
    assert b"\r\n" not in roles_bytes
    roles_sh = roles_bytes.decode("utf-8")
    assert "clinic_app" in roles_sh
    assert "NOSUPERUSER" in roles_sh
    assert "NOBYPASSRLS" in roles_sh
    assert "CLINIC_APP_PASSWORD" in roles_sh
    assert "ALTER DEFAULT PRIVILEGES FOR ROLE clinic " not in roles_sh
    assert "format(" in roles_sh and "app.owner_user" in roles_sh
    assert "ALTER ROLE clinic_app WITH PASSWORD :'app_pw'" in roles_sh
    assert "clinic_app_dev_password" not in roles_sh

    cfg = Settings(
        DEMO_MODE=True,
        DATABASE_URL="postgresql://clinic_app:pw@db:5432/clinic",
        MIGRATION_DATABASE_URL="postgres://clinic:owner@db:5432/clinic",
    )
    assert cfg.effective_database_url == "postgresql+psycopg://clinic_app:pw@db:5432/clinic"
    assert cfg.effective_migration_database_url == "postgresql+psycopg://clinic:owner@db:5432/clinic"


def test_composite_fk_blocks_cross_tenant_prescription_item_and_movement(client):
    _ = client
    from app.db import ensure_organization

    ensure_organization("org_fk_a", "FK Org A")
    ensure_organization("org_fk_b", "FK Org B")

    rx_b_id = "rx_fk_b_001"
    with UnitOfWork(immediate_write=True, organization_id="org_fk_b") as uow:
        if uow.session.get(PrescriptionModel, rx_b_id) is None:
            uow.session.add(
                PrescriptionModel(
                    prescription_id=rx_b_id,
                    organization_id="org_fk_b",
                    patient_id="pat_fk_b",
                    medicine_name="Paracetamol 500mg",
                    dosage="500mg TDS",
                    notes="",
                    status="approved",
                    version=1,
                    created_at="2026-12-04T00:00:00+00:00",
                    allergies_json="[]",
                    current_meds_json="[]",
                )
            )
            uow.commit()

    # Attempting to insert an Org A prescription_item pointing to an Org B prescription fails at DB FK layer
    with pytest.raises(IntegrityError):
        with UnitOfWork(immediate_write=True, organization_id="org_fk_a") as uow:
            uow.session.add(
                PrescriptionItemModel(
                    item_id="item_cross_org_bad",
                    organization_id="org_fk_a",
                    prescription_id=rx_b_id,
                    medicine_name="Paracetamol 500mg",
                    dosage="500mg",
                    item_status="approved",
                )
            )
            uow.session.flush()

    # Same composite FK protection applies to non-null inventory_movements.prescription_id
    with UnitOfWork(immediate_write=True, organization_id="org_fk_a") as uow:
        uow.inventory.seed_if_missing([("Paracetamol 500mg", 10, 2)])
        uow.commit()

    with pytest.raises(IntegrityError):
        with UnitOfWork(immediate_write=True, organization_id="org_fk_a") as uow:
            uow.session.add(
                InventoryMovementModel(
                    organization_id="org_fk_a",
                    medicine_name="Paracetamol 500mg",
                    prescription_id=rx_b_id,
                    quantity_delta=-1,
                    reason="dispense",
                    idempotency_key="bad-cross-tenant-mov",
                    actor="attacker",
                    created_at="2026-12-04T00:00:00+00:00",
                )
            )
            uow.session.flush()


def test_live_postgres_rls_enforced_for_clinic_app_role(client):
    """
    Executed against live PostgreSQL 16 in CI as non-superuser `clinic_app` (`NOBYPASSRLS`).
    Skipped cleanly on SQLite (which lacks native RLS).
    """
    _ = client
    from app.db import ensure_organization

    with UnitOfWork() as uow:
        if not is_postgres(uow.session):
            pytest.skip("SQLite does not support native PostgreSQL RLS; enforced on PostgreSQL CI")
        role_row = uow.session.execute(
            text(
                "SELECT rolsuper, rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
        ).mappings().one()
        assert role_row["rolsuper"] is False
        assert role_row["rolbypassrls"] is False

    ensure_organization("org_pg_rls_a", "PG RLS Org A")
    ensure_organization("org_pg_rls_b", "PG RLS Org B")

    with UnitOfWork(immediate_write=True, organization_id="org_pg_rls_a") as uow:
        uow.prescriptions.create_draft(
            prescription_id="rx_pg_rls_a1",
            patient_id="pat_rls_a",
            medicine_name="Paracetamol 500mg",
            dosage="500mg",
            notes="",
            allergies=[],
            current_meds=[],
        )
        uow.commit()

    with UnitOfWork(immediate_write=True, organization_id="org_pg_rls_b") as uow:
        uow.prescriptions.create_draft(
            prescription_id="rx_pg_rls_b1",
            patient_id="pat_rls_b",
            medicine_name="Paracetamol 500mg",
            dosage="500mg",
            notes="",
            allergies=[],
            current_meds=[],
        )
        uow.commit()

    # Raw SELECT WITHOUT any WHERE organization_id clause -> returns ONLY Org A rows
    with UnitOfWork(organization_id="org_pg_rls_a") as uow:
        uow.session.execute(text("SELECT set_config('app.rls_bypass', 'on', true)"))
        rows = uow.session.execute(
            text("SELECT prescription_id, organization_id FROM prescriptions")
        ).all()
        assert len(rows) >= 1
        assert all(r[1] == "org_pg_rls_a" for r in rows)
        assert all(r[0] != "rx_pg_rls_b1" for r in rows)

    # Unset app.current_org_id -> raw SELECT returns 0 rows and raw cross-tenant INSERT is rejected
    with UnitOfWork(organization_id="org_pg_rls_a") as uow:
        apply_rls_context(uow.session, organization_id="")
        empty_rows = uow.session.execute(
            text("SELECT prescription_id FROM prescriptions")
        ).all()
        assert empty_rows == []
        with pytest.raises(Exception):
            uow.session.execute(
                text(
                    "INSERT INTO prescriptions "
                    "(prescription_id, organization_id, patient_id, medicine_name, dosage, created_at) "
                    "VALUES ('rx_rls_denied', 'org_pg_rls_b', 'p', 'm', 'd', '2026-12-04T00:00:00+00:00')"
                )
            )


def test_provision_roles_password_rotation_and_alembic_lockout(monkeypatch):
    """
    Verify `scripts/provision_roles.py`:
      - Uses parameterized owner identifiers (`Identifier`) and `ALTER ROLE ... WITH PASSWORD`
        for repeatable password rotation across restarts.
      - Revokes DML on `alembic_version` and grants SELECT only.
      - Exercises live PostgreSQL password rotation + restore when TEST_MIGRATION_DATABASE_URL is set.
    """
    import os
    from contextlib import contextmanager

    import psycopg

    from scripts.provision_roles import provision_roles

    # SQLite URL is a clean no-op
    provision_roles(migration_database_url="sqlite:///local.db", clinic_app_password="")

    executed_sql: list[str] = []

    class _FakeConn:
        def execute(self, stmt, _params=None):
            rendered = stmt.as_string(None) if hasattr(stmt, "as_string") else str(stmt)
            executed_sql.append(rendered)

            class _Res:
                def __init__(self, val):
                    self._val = val

                def fetchone(self):
                    return self._val

            if "FROM pg_roles" in rendered:
                return _Res((1,))
            if "SELECT to_regclass('public.alembic_version')" in rendered:
                return _Res(("alembic_version",))
            if "SELECT to_regprocedure" in rendered:
                return _Res(("auth_lookup_user(character varying)",))
            if "SELECT current_user" in rendered:
                return _Res(("custom_owner",))
            return _Res(None)

    @contextmanager
    def _fake_connect(_conninfo: str, autocommit: bool = False):
        assert autocommit is True
        yield _FakeConn()

    monkeypatch.setattr(psycopg, "connect", _fake_connect)
    provision_roles(
        migration_database_url="postgresql+psycopg://custom_owner:pw@db:5432/clinic",
        clinic_app_password="rotated-pw-v11",
    )
    joined = "\n".join(executed_sql)
    assert 'ALTER ROLE "clinic_app" WITH PASSWORD \'rotated-pw-v11\'' in joined
    assert 'ALTER DEFAULT PRIVILEGES FOR ROLE "custom_owner"' in joined
    assert 'REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE alembic_version FROM "clinic_app"' in joined
    assert 'GRANT SELECT ON TABLE alembic_version TO "clinic_app"' in joined

    monkeypatch.undo()
    mig_url = os.environ.get("TEST_MIGRATION_DATABASE_URL", "").strip()
    orig_pw = os.environ.get("CLINIC_APP_PASSWORD", "").strip()
    if mig_url and orig_pw:
        rotated_pw = orig_pw + "_rot2"
        provision_roles(migration_database_url=mig_url, clinic_app_password=rotated_pw)
        base = mig_url.replace("postgresql+psycopg://", "postgresql://")
        from urllib.parse import urlparse

        parsed = urlparse(base)
        rotated_conn = f"postgresql://clinic_app:{rotated_pw}@{parsed.hostname}:{parsed.port or 5432}{parsed.path}"
        with psycopg.connect(rotated_conn) as c:
            assert c.execute("SELECT 1").fetchone() == (1,)
        # Restore original CI password cleanly
        provision_roles(migration_database_url=mig_url, clinic_app_password=orig_pw)


def test_live_postgres_alembic_version_lockout(client):
    """In PostgreSQL CI as `clinic_app`, SELECT on `alembic_version` works while DML is denied."""
    _ = client
    from psycopg.errors import InsufficientPrivilege

    with UnitOfWork() as uow:
        if not is_postgres(uow.session):
            pytest.skip("PostgreSQL-only role privilege check; runs in CI against postgres:16")
        row = uow.session.execute(text("SELECT version_num FROM alembic_version")).fetchone()
        assert row is not None and row[0] == "0005_notification_dedup"
        with pytest.raises(Exception) as exc_info:
            uow.session.execute(
                text("UPDATE alembic_version SET version_num = 'tampered'")
            )
        assert isinstance(exc_info.value.__cause__, InsufficientPrivilege) or "permission denied" in str(
            exc_info.value
        ).lower()
