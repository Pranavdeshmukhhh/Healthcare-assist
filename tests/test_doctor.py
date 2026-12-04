"""Tests for /doctor/* endpoints — authenticated as doctor_demo."""


def test_visit_returns_draft(client, doctor_headers):
    resp = client.post("/doctor/visit", json={
        "patient_id": "test_visit_001",
        "symptoms": "headache and mild fever",
        "use_memory": False,
    }, headers=doctor_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["prescription"]["status"] == "draft"
    assert data["prescription"]["patient_id"] == "test_visit_001"
    assert "ai_diagnosis" in data
    assert "warning" in data
    assert "memory_used" in data
    assert "is_new_patient" in data


def test_visit_unauthenticated_returns_401(client):
    resp = client.post("/doctor/visit", json={
        "patient_id": "test_unauth",
        "symptoms": "headache",
        "use_memory": False,
    })
    assert resp.status_code == 401


def test_visit_draft_not_visible_in_pharmacy_pending(client, doctor_headers, pharmacist_headers):
    resp = client.post("/doctor/visit", json={
        "patient_id": "test_pending_isolation",
        "symptoms": "sore throat",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = resp.json()["prescription"]["prescription_id"]

    pending = client.get("/pharmacy/pending", headers=pharmacist_headers).json()["pending"]
    assert rx_id not in [p["prescription_id"] for p in pending]


def test_approve_moves_to_pending(client, doctor_headers, pharmacist_headers):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_approve_001",
        "symptoms": "blood sugar high",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]

    approve = client.post("/doctor/approve",
                          json={"prescription_id": rx_id},
                          headers=doctor_headers)
    assert approve.status_code == 200
    assert approve.json()["status"] == "approved"

    pending = client.get("/pharmacy/pending", headers=pharmacist_headers).json()["pending"]
    assert any(p["prescription_id"] == rx_id for p in pending)


def test_approve_doctor_can_edit_medicine(client, doctor_headers):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_edit_approve",
        "symptoms": "fever",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]

    approve = client.post("/doctor/approve", json={
        "prescription_id": rx_id,
        "medicine_name": "Paracetamol 650mg",
        "dosage": "650mg three times daily",
    }, headers=doctor_headers)
    assert approve.status_code == 200
    assert approve.json()["medicine_name"] == "Paracetamol 650mg"
    assert approve.json()["dosage"] == "650mg three times daily"


def test_approve_nonexistent_returns_404(client, doctor_headers):
    resp = client.post("/doctor/approve",
                       json={"prescription_id": "rx_ghost_000"},
                       headers=doctor_headers)
    assert resp.status_code == 404


def test_approve_twice_returns_409(client, doctor_headers):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_double_approve",
        "symptoms": "cough",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]
    first = client.post("/doctor/approve", json={"prescription_id": rx_id}, headers=doctor_headers)
    assert first.status_code == 200
    resp = client.post("/doctor/approve", json={"prescription_id": rx_id}, headers=doctor_headers)
    assert resp.status_code == 409


def test_reject_sets_status(client, doctor_headers):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_reject_001",
        "symptoms": "dizziness",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]

    reject = client.post("/doctor/reject",
                         json={"prescription_id": rx_id},
                         headers=doctor_headers)
    assert reject.status_code == 200
    assert reject.json()["status"] == "rejected"


def test_reject_nonexistent_returns_404(client, doctor_headers):
    resp = client.post("/doctor/reject",
                       json={"prescription_id": "rx_ghost_999"},
                       headers=doctor_headers)
    assert resp.status_code == 404


def test_rejected_not_in_pharmacy_pending(client, doctor_headers, pharmacist_headers):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_reject_isolation",
        "symptoms": "headache",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]
    client.post("/doctor/reject", json={"prescription_id": rx_id}, headers=doctor_headers)

    pending = client.get("/pharmacy/pending", headers=pharmacist_headers).json()["pending"]
    assert not any(p["prescription_id"] == rx_id for p in pending)


def test_approve_blocks_contraindicated_with_409_and_allows_with_override(
    client, doctor_headers, owner_headers
):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_contra_gate_001",
        "symptoms": "sore throat",
        "use_memory": False,
        "patient_allergies": ["penicillin"],
        "current_meds": ["domperidone"],
    }, headers=doctor_headers)
    assert visit.status_code == 200
    rx_id = visit.json()["prescription"]["prescription_id"]

    # Editing medicine to Augmentin 625mg (amoxicillin) for a penicillin-allergic patient -> 409
    blocked = client.post("/doctor/approve", json={
        "prescription_id": rx_id,
        "medicine_name": "Augmentin 625mg",
    }, headers=doctor_headers)
    assert blocked.status_code == 409

    # Short override (<10 chars) must still be blocked
    short_override = client.post("/doctor/approve", json={
        "prescription_id": rx_id,
        "medicine_name": "Augmentin 625mg",
        "override_reason": "too short",
    }, headers=doctor_headers)
    assert short_override.status_code == 409

    # Valid override (>=10 chars) succeeds and records audit entry
    allowed = client.post("/doctor/approve", json={
        "prescription_id": rx_id,
        "medicine_name": "Augmentin 625mg",
        "override_reason": "Desensitization protocol under close inpatient monitoring",
    }, headers=doctor_headers)
    assert allowed.status_code == 200
    assert allowed.json()["status"] == "approved"

    audit = client.get("/admin/audit?page=1&page_size=10", headers=owner_headers).json()
    matching = [
        item for item in audit["items"]
        if item["entity_id"] == rx_id and item["action"] == "prescription_contraindicated_override"
    ]
    assert len(matching) == 1


def test_patient_profile_persists_across_visits(client, doctor_headers):
    # Visit 1 stores allergy + current med in patient_profiles
    v1 = client.post("/doctor/visit", json={
        "patient_id": "test_persist_profile_001",
        "symptoms": "mild headache",
        "use_memory": False,
        "patient_allergies": ["penicillin"],
        "current_meds": ["domperidone"],
    }, headers=doctor_headers)
    assert v1.status_code == 200

    # Visit 2 omits patient_allergies/current_meds; approval with Azithromycin (QTc w/ domperidone) still blocked
    v2 = client.post("/doctor/visit", json={
        "patient_id": "test_persist_profile_001",
        "symptoms": "cough",
        "use_memory": False,
    }, headers=doctor_headers)
    assert v2.status_code == 200
    rx_id = v2.json()["prescription"]["prescription_id"]

    blocked = client.post("/doctor/approve", json={
        "prescription_id": rx_id,
        "medicine_name": "Azithromycin 500mg",
    }, headers=doctor_headers)
    assert blocked.status_code == 409


def test_alembic_single_source_of_truth_no_collision(tmp_path, monkeypatch):
    import sqlite3

    from app import config, db
    from app.infrastructure.database import dispose_all_engines, run_migrations

    fresh_db = str(tmp_path / "alembic_sot.db")
    monkeypatch.setattr(config.settings, "DATABASE_URL", "")
    monkeypatch.setattr(config.settings, "DB_PATH", fresh_db)
    dispose_all_engines()
    try:
        run_migrations()
        db.init_db()
        run_migrations()
    finally:
        dispose_all_engines()

    conn = sqlite3.connect(fresh_db)
    tables = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
    }
    outbox_cols = {r[1] for r in conn.execute("PRAGMA table_info(outbox_events)").fetchall()}
    audit_cols = {r[1] for r in conn.execute("PRAGMA table_info(audit_log)").fetchall()}
    conn.close()

    for tbl in (
        "alembic_version",
        "organizations",
        "users",
        "patient_profiles",
        "prescriptions",
        "prescription_items",
        "inventory",
        "inventory_movements",
        "idempotency_keys",
        "audit_log",
        "drug_cache",
        "outbox_events",
        "notification_dedup",
    ):
        assert tbl in tables, f"Missing table {tbl}"
    assert {"organization_id", "lease_owner", "lease_expires_at", "fence_token", "trace_id", "traceparent"}.issubset(outbox_cols)
    assert {"organization_id", "prev_hash", "event_hash"}.issubset(audit_cols)


def test_concurrent_approve_approve_only_one_succeeds(client, doctor_headers):
    from concurrent.futures import ThreadPoolExecutor

    visit = client.post("/doctor/visit", json={
        "patient_id": "test_conc_app_001",
        "symptoms": "fever",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]

    def _approve():
        return client.post(
            "/doctor/approve",
            json={"prescription_id": rx_id},
            headers=doctor_headers,
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted([f.result() for f in [pool.submit(_approve), pool.submit(_approve)]])
    assert codes == [200, 409]


def test_concurrent_approve_reject_only_one_succeeds(client, doctor_headers):
    from concurrent.futures import ThreadPoolExecutor

    visit = client.post("/doctor/visit", json={
        "patient_id": "test_conc_ar_001",
        "symptoms": "headache",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]

    def _approve():
        return client.post(
            "/doctor/approve",
            json={"prescription_id": rx_id},
            headers=doctor_headers,
        ).status_code

    def _reject():
        return client.post(
            "/doctor/reject",
            json={"prescription_id": rx_id},
            headers=doctor_headers,
        ).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        codes = sorted([f.result() for f in [pool.submit(_approve), pool.submit(_reject)]])
    assert codes == [200, 409]


def test_xss_patient_id_rejected_and_static_ui_hardened(client, doctor_headers):
    xss_payload = "<img src=x onerror=alert(1)>"
    r_visit = client.post("/doctor/visit", json={
        "patient_id": xss_payload,
        "symptoms": "fever",
        "use_memory": False,
    }, headers=doctor_headers)
    assert r_visit.status_code == 422

    r_summary = client.get(f"/patient/{xss_payload}/summary", headers=doctor_headers)
    assert r_summary.status_code in (404, 422)

    # Markup inside symptoms/notes is valid text input (stored safely, never 500)
    r_notes = client.post("/doctor/visit", json={
        "patient_id": "test_xss_notes_001",
        "symptoms": "cough <script>alert(1)</script>",
        "notes": "<img src=x onerror=alert(1)>",
        "use_memory": False,
    }, headers=doctor_headers)
    assert r_notes.status_code == 200

    import pathlib
    import re

    static_dir = pathlib.Path(__file__).resolve().parent.parent / "static"
    for fname in ("index.html", "doctor.html", "pharmacy.html"):
        html = (static_dir / fname).read_text(encoding="utf-8")
        assert "/static/auth.js" in html
        assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html, flags=re.I)
        assert not re.search(r"\son[a-z]+\s*=", html, flags=re.I)

    auth_js = (static_dir / "auth.js").read_text(encoding="utf-8")
    assert "function escapeHtml(" in auth_js
    assert "demo_mode" in auth_js
    assert "/auth/login" in auth_js
    assert "res.status === 401" in auth_js

    for js_name in ("doctor.js", "pharmacy.js", "index.js"):
        js_src = (static_dir / js_name).read_text(encoding="utf-8")
        assert "ClinicAuth.authFetch" in js_src
        # No raw unauthenticated fetch() calls remain in page scripts
        assert not re.search(r"\bfetch\(", js_src)


def test_visit_checks_all_medicines_in_multi_drug_rx(client, doctor_headers, monkeypatch):
    monkeypatch.setattr(
        "app.routers.doctor.groq_chat",
        lambda _sys, _usr: (
            '{"alert": "", "summary": "Pharyngitis with fever.", '
            '"prescription": ['
            '{"drug": "Paracetamol 500mg", "dose": "500mg", "frequency": "TDS", "duration": "3 days"},'
            '{"drug": "Amoxicillin 500mg", "dose": "500mg", "frequency": "TDS", "duration": "5 days"}'
            '], "memory_used": [], "advice": [], "follow_up": "3 days"}'
        ),
    )

    resp = client.post("/doctor/visit", json={
        "patient_id": "test_multi_rx_001",
        "symptoms": "sore throat and fever",
        "use_memory": False,
        "patient_allergies": ["penicillin"],
    }, headers=doctor_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert data["has_blocking_findings"] is True
    assert any(
        f["type"] == "allergy" and f["drug"] == "amoxicillin"
        for f in data["safety_findings"]
    )
    # All items in rx_list must also be persisted onto prescription_items
    assert len(data["prescription"]["items"]) == 2
    rx_id = data["prescription"]["prescription_id"]
    # Even without overriding medicine_name, approving multi-item Rx must block because item 1 is Amoxicillin
    blocked = client.post("/doctor/approve", json={"prescription_id": rx_id}, headers=doctor_headers)
    assert blocked.status_code == 409


def test_multi_item_prescription_persists_approves_and_dispenses_all_items(
    client, doctor_headers, pharmacist_headers, monkeypatch
):
    from app.infrastructure.unit_of_work import UnitOfWork

    monkeypatch.setattr(
        "app.routers.doctor.groq_chat",
        lambda _sys, _usr: (
            '{"alert": "", "summary": "Viral URI with allergic rhinitis.", '
            '"prescription": ['
            '{"drug": "Paracetamol 500mg", "dose": "500mg", "frequency": "TDS", "duration": "3 days"},'
            '{"drug": "Cetirizine 10mg", "dose": "10mg", "frequency": "OD", "duration": "5 days"}'
            '], "memory_used": [], "advice": [], "follow_up": "5 days"}'
        ),
    )

    with UnitOfWork() as uow:
        para_before = uow.inventory.get_item("Paracetamol 500mg")["quantity"]  # type: ignore[index]
        cet_before = uow.inventory.get_item("Cetirizine 10mg")["quantity"]  # type: ignore[index]

    visit = client.post("/doctor/visit", json={
        "patient_id": "test_multi_e2e_001",
        "symptoms": "fever and runny nose",
        "use_memory": False,
    }, headers=doctor_headers)
    assert visit.status_code == 200
    rx = visit.json()["prescription"]
    rx_id = rx["prescription_id"]
    assert [it["medicine_name"] for it in rx["items"]] == [
        "Paracetamol 500mg",
        "Cetirizine 10mg",
    ]

    approve = client.post("/doctor/approve", json={"prescription_id": rx_id}, headers=doctor_headers)
    assert approve.status_code == 200
    assert len(approve.json()["items"]) == 2
    assert all(it["item_status"] == "approved" for it in approve.json()["items"])

    disp = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers={**pharmacist_headers, "Idempotency-Key": f"multi-{rx_id}"},
    )
    assert disp.status_code == 200
    ddata = disp.json()
    assert len(ddata["dispensed_items"]) == 2

    with UnitOfWork() as uow:
        para_after = uow.inventory.get_item("Paracetamol 500mg")["quantity"]  # type: ignore[index]
        cet_after = uow.inventory.get_item("Cetirizine 10mg")["quantity"]  # type: ignore[index]
        persisted = uow.prescriptions.get_by_id(rx_id)
    assert para_after == para_before - 1
    assert cet_after == cet_before - 1
    assert persisted is not None
    assert all(it["item_status"] == "dispensed" for it in persisted["items"])


def test_visit_surfaces_degraded_memory_recall_without_leaking_phi(
    client, doctor_headers, monkeypatch
):
    import io
    import json
    import logging

    from app.services.tracing import StructuredJsonFormatter

    calls = 0

    async def flaky_recall(_bank_id: str, _query: str):
        nonlocal calls
        calls += 1
        if calls == 1:
            return "Patient visited for mild cough.", False
        raise RuntimeError("Hindsight secondary allergy timeout")

    monkeypatch.setattr("app.routers.doctor.recall_patient", flaky_recall)

    buf = io.StringIO()
    handler = logging.StreamHandler(buf)
    handler.setFormatter(StructuredJsonFormatter())
    doc_log = logging.getLogger("clinic.doctor")
    prev_level = doc_log.level
    doc_log.setLevel(logging.WARNING)
    doc_log.addHandler(handler)
    try:
        resp = client.post(
            "/doctor/visit",
            json={"patient_id": "sensitive_phi_degraded_99", "symptoms": "fever", "use_memory": True},
            headers=doctor_headers,
        )
    finally:
        doc_log.removeHandler(handler)
        doc_log.setLevel(prev_level)

    assert resp.status_code == 200
    data = resp.json()
    assert data["memory_degraded"] is True
    assert isinstance(data["memory_warnings"], list) and len(data["memory_warnings"]) >= 1

    log_msgs = [json.loads(line)["msg"] for line in buf.getvalue().splitlines() if line.strip().startswith("{")]
    assert any("event=memory_recall_degraded" in m and "stage=secondary" in m for m in log_msgs)
    assert all("sensitive_phi_degraded_99" not in m for m in log_msgs)

    # Normal memory_degraded=False when use_memory=False
    ok_resp = client.post(
        "/doctor/visit",
        json={"patient_id": "ok_degraded_flag_1", "symptoms": "fever", "use_memory": False},
        headers=doctor_headers,
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["memory_degraded"] is False
    assert ok_resp.json()["memory_warnings"] == []


def test_approve_major_findings_require_explicit_acknowledgement(
    client, doctor_headers, owner_headers
):
    # Penicillin allergy + Cefixime -> major CROSS_REACTIVITY finding (non-contraindicated)
    visit = client.post(
        "/doctor/visit",
        json={
            "patient_id": "test_major_ack_001",
            "symptoms": "fever",
            "use_memory": False,
            "patient_allergies": ["penicillin"],
        },
        headers=doctor_headers,
    )
    assert visit.status_code == 200
    rx_id = visit.json()["prescription"]["prescription_id"]

    # Approving Cefixime WITHOUT acknowledge_major=true or override_reason -> 409
    blocked = client.post(
        "/doctor/approve",
        json={"prescription_id": rx_id, "medicine_name": "Cefixime 200mg"},
        headers=doctor_headers,
    )
    assert blocked.status_code == 409
    assert "acknowledge_major" in blocked.json()["detail"]

    # Contraindicated Amoxicillin must STILL block even if acknowledge_major=True
    still_blocked = client.post(
        "/doctor/approve",
        json={
            "prescription_id": rx_id,
            "medicine_name": "Amoxicillin 500mg",
            "acknowledge_major": True,
        },
        headers=doctor_headers,
    )
    assert still_blocked.status_code == 409

    # Major finding succeeds with acknowledge_major=True and records major_acknowledged in audit_log
    approved = client.post(
        "/doctor/approve",
        json={
            "prescription_id": rx_id,
            "medicine_name": "Cefixime 200mg",
            "acknowledge_major": True,
        },
        headers=doctor_headers,
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    import json

    audit = client.get("/admin/audit?page=1&page_size=20", headers=owner_headers).json()
    matching = [item for item in audit["items"] if item["entity_id"] == rx_id and item["action"] == "prescription_override"]
    assert len(matching) == 1
    details = json.loads(matching[0]["details_json"])
    assert details["major_acknowledged"] is True
    assert details["major_findings"] >= 1
