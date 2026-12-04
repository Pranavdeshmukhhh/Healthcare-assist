"""Tests for /pharmacy/* and /inventory endpoints."""


def _create_approved_rx(client, doctor_headers: dict, patient_id: str, symptoms: str) -> str:
    """Helper: create a visit and approve it; return the prescription_id."""
    visit = client.post("/doctor/visit", json={
        "patient_id": patient_id,
        "symptoms": symptoms,
        "use_memory": False,
    }, headers=doctor_headers)
    assert visit.status_code == 200, f"Visit failed: {visit.text}"
    rx_id = visit.json()["prescription"]["prescription_id"]
    approve = client.post("/doctor/approve",
                          json={"prescription_id": rx_id},
                          headers=doctor_headers)
    assert approve.status_code == 200, f"Approve failed: {approve.text}"
    return rx_id


def test_pending_returns_list(client, pharmacist_headers):
    resp = client.get("/pharmacy/pending", headers=pharmacist_headers)
    assert resp.status_code == 200
    assert "pending" in resp.json()
    assert isinstance(resp.json()["pending"], list)


def test_pending_unauthenticated_returns_401(client):
    resp = client.get("/pharmacy/pending")
    assert resp.status_code == 401


def test_dispense_decrements_stock(client, doctor_headers, pharmacist_headers):
    rx_id = _create_approved_rx(client, doctor_headers, "test_dispense_stock", "fever")

    inv_before = {
        m["medicine_name"]: m["quantity"]
        for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]
    }

    resp = client.post("/pharmacy/dispense",
                       json={"prescription_id": rx_id},
                       headers=pharmacist_headers)
    assert resp.status_code == 200
    dispensed = resp.json()["dispensed_medicine"]

    inv_after = {
        m["medicine_name"]: m["quantity"]
        for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]
    }

    assert inv_after[dispensed] == inv_before[dispensed] - 1


def test_dispense_removes_from_pending(client, doctor_headers, pharmacist_headers):
    rx_id = _create_approved_rx(client, doctor_headers, "test_dispense_pending", "headache")
    client.post("/pharmacy/dispense",
                json={"prescription_id": rx_id},
                headers=pharmacist_headers)

    pending = client.get("/pharmacy/pending", headers=pharmacist_headers).json()["pending"]
    assert not any(p["prescription_id"] == rx_id for p in pending)


def test_dispense_nonexistent_returns_404(client, pharmacist_headers):
    resp = client.post("/pharmacy/dispense",
                       json={"prescription_id": "rx_no_such"},
                       headers=pharmacist_headers)
    assert resp.status_code == 404


def test_dispense_unauthenticated_returns_401(client):
    resp = client.post("/pharmacy/dispense", json={"prescription_id": "rx_any"})
    assert resp.status_code == 401


def test_dispense_response_schema(client, doctor_headers, pharmacist_headers):
    rx_id = _create_approved_rx(client, doctor_headers, "test_dispense_schema", "body ache")
    data = client.post("/pharmacy/dispense",
                       json={"prescription_id": rx_id},
                       headers=pharmacist_headers).json()
    for field in ("prescription_id", "dispensed_medicine", "original_medicine", "dosage"):
        assert field in data, f"Missing field: {field}"


def test_inventory_has_90_plus_medicines(client, doctor_headers):
    resp = client.get("/inventory", headers=doctor_headers)
    assert resp.status_code == 200
    inv = resp.json()["inventory"]
    assert len(inv) >= 90, f"Expected 90+ medicines, got {len(inv)}"


def test_inventory_metformin_in_stock(client, pharmacist_headers):
    inv = {m["medicine_name"]: m
           for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]}
    assert "Metformin 500mg" in inv
    assert inv["Metformin 500mg"]["quantity"] > 0


def test_inventory_amoxicillin_500_out_of_stock(client, pharmacist_headers):
    """Amoxicillin 500mg is seeded at qty=0 to trigger the substitution demo."""
    inv = {m["medicine_name"]: m
           for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]}
    assert "Amoxicillin 500mg" in inv
    assert inv["Amoxicillin 500mg"]["quantity"] == 0


def test_inventory_unauthenticated_returns_401(client):
    resp = client.get("/inventory")
    assert resp.status_code == 401


def test_out_of_stock_antibiotic_fails_closed_409_demo_mode(
    client, doctor_headers, pharmacist_headers, owner_headers
):
    visit = client.post("/doctor/visit", json={
        "patient_id": "test_oos_abx_001",
        "symptoms": "fever",
        "use_memory": False,
    }, headers=doctor_headers)
    assert visit.status_code == 200
    rx_id = visit.json()["prescription"]["prescription_id"]

    # Amoxicillin 500mg is seeded at qty=0
    approve = client.post("/doctor/approve", json={
        "prescription_id": rx_id,
        "medicine_name": "Amoxicillin 500mg",
    }, headers=doctor_headers)
    assert approve.status_code == 200

    inv_before = {
        m["medicine_name"]: m["quantity"]
        for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]
    }

    disp = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers=pharmacist_headers,
    )
    assert disp.status_code == 409
    assert "out of stock" in disp.json()["detail"].lower()

    # Zero other inventory items were decremented
    inv_after = {
        m["medicine_name"]: m["quantity"]
        for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]
    }
    assert inv_after == inv_before

    # Prescription stays pending (not fulfilled with a random substitute)
    pending = client.get("/pharmacy/pending", headers=pharmacist_headers).json()["pending"]
    assert any(p["prescription_id"] == rx_id for p in pending)

    audit = client.get("/admin/audit?page=1&page_size=10", headers=owner_headers).json()
    assert any(
        item["entity_id"] == rx_id and item["action"] == "dispense_blocked_out_of_stock"
        for item in audit["items"]
    )


def test_out_of_stock_chronic_med_fails_closed_even_if_llm_fails(
    client, doctor_headers, pharmacist_headers, monkeypatch
):
    from app.infrastructure.unit_of_work import UnitOfWork

    with UnitOfWork(immediate_write=True) as uow:
        uow.inventory.seed_if_missing([("ZeroChronicMed 10mg", 0, 5)])
        uow.commit()

    def boom(*_args, **_kwargs):
        raise RuntimeError("External LLM unavailable")

    monkeypatch.setattr("app.services.llm.groq_chat", boom)

    visit = client.post("/doctor/visit", json={
        "patient_id": "test_oos_chronic_001",
        "symptoms": "routine checkup",
        "use_memory": False,
    }, headers=doctor_headers)
    rx_id = visit.json()["prescription"]["prescription_id"]
    client.post("/doctor/approve", json={
        "prescription_id": rx_id,
        "medicine_name": "ZeroChronicMed 10mg",
    }, headers=doctor_headers)

    disp = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers=pharmacist_headers,
    )
    assert disp.status_code == 409


def test_llm_fallback_never_returns_pharmacy_substitute():
    import json

    from app.services.llm import _fallback_rule_engine

    out = json.loads(_fallback_rule_engine(
        "You are a pharmacist AI.",
        "Amoxicillin 500mg is out of stock. Pick the best safe alternative.",
    ))
    assert "alternative" not in out
    assert "substitute" not in out


def test_inventory_persists_across_init_db_restart(client, doctor_headers, pharmacist_headers):
    from app.db import init_db

    rx_id = _create_approved_rx(client, doctor_headers, "test_restart_persist", "fever")
    inv_before = {
        m["medicine_name"]: m["quantity"]
        for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]
    }
    disp = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers=pharmacist_headers,
    )
    assert disp.status_code == 200
    med = disp.json()["dispensed_medicine"]
    expected_qty = inv_before[med] - 1

    # Simulate application restart calling init_db()
    init_db()

    inv_after_restart = {
        m["medicine_name"]: m["quantity"]
        for m in client.get("/inventory", headers=pharmacist_headers).json()["inventory"]
    }
    assert inv_after_restart[med] == expected_qty


def test_atomic_stock_guard_prevents_negative_stock():
    import pytest

    from app.domain.prescription import InsufficientStockError, PrescriptionStatus
    from app.infrastructure.unit_of_work import UnitOfWork

    with UnitOfWork(immediate_write=True) as uow:
        uow.inventory.seed_if_missing([("AtomicTestMed 10mg", 1, 1)])
        uow.prescriptions.create(
            prescription_id="rx_atom_1",
            patient_id="p_atom",
            medicine_name="AtomicTestMed 10mg",
            dosage="OD",
            notes="",
            created_at="2026-01-01",
            allergies=[],
            current_meds=[],
            status=PrescriptionStatus.APPROVED,
        )
        uow.prescriptions.create(
            prescription_id="rx_atom_2",
            patient_id="p_atom",
            medicine_name="AtomicTestMed 10mg",
            dosage="OD",
            notes="",
            created_at="2026-01-01",
            allergies=[],
            current_meds=[],
            status=PrescriptionStatus.APPROVED,
        )
        uow.commit()

    with UnitOfWork(immediate_write=True) as uow:
        qty1, _ = uow.inventory.lock_and_decrement(
            medicine_name="AtomicTestMed 10mg",
            prescription_id="rx_atom_1",
            idempotency_key="atom-1",
            actor="pharmacist_demo",
        )
        uow.prescriptions.transition_status(
            prescription_id="rx_atom_1",
            expected_status=PrescriptionStatus.APPROVED,
            target_status=PrescriptionStatus.DISPENSED,
            expected_version=1,
        )
        uow.commit()
    assert qty1 == 0

    with pytest.raises(InsufficientStockError), UnitOfWork(immediate_write=True) as uow:
        uow.inventory.lock_and_decrement(
            medicine_name="AtomicTestMed 10mg",
            prescription_id="rx_atom_2",
            idempotency_key="atom-2",
            actor="pharmacist_demo",
        )

    with UnitOfWork() as uow:
        item = uow.inventory.get_item("AtomicTestMed 10mg")
        rx2 = uow.prescriptions.get_by_id("rx_atom_2")
        assert item is not None and item["quantity"] == 0
        assert rx2 is not None and rx2["status"] == "approved"
        assert uow.inventory.sum_movements("AtomicTestMed 10mg") == 0
