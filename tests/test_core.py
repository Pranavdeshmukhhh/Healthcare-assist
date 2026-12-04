"""
Core integration tests — end-to-end clinical workflow verification.

Tests:
1. Allergy rule catches amoxicillin for penicillin-allergic patient
2. Full visit -> approve -> pending -> dispense flow
3. Dispensing stock decrement is correct
4. Failed/unconfigured LLM returns fallback, not 500
5. Patient summary returns safe fallback in demo mode
"""
from app.services.safety import check_prescription, has_blocking_findings


def test_allergy_rule_blocks_amoxicillin_for_penicillin_allergy():
    """Deterministic safety checker catches amoxicillin when patient has penicillin allergy."""
    findings = check_prescription(
        patient_allergies=["penicillin"],
        current_meds=[],
        proposed_items=["Amoxicillin 500mg"],
    )
    assert len(findings) > 0, "Should produce at least one finding"
    allergy_findings = [f for f in findings if f.type == "allergy"]
    assert len(allergy_findings) > 0, "Should have an allergy finding"
    assert allergy_findings[0].severity == "contraindicated"
    assert has_blocking_findings(findings), "Allergy finding should be blocking"


def test_full_visit_approve_dispense_flow(client, doctor_headers, pharmacist_headers):
    """End-to-end: visit creates draft, approve moves to pending, dispense decrements stock."""
    resp = client.post(
        "/doctor/visit",
        json={"patient_id": "test_p1", "symptoms": "mild headache", "use_memory": True},
        headers=doctor_headers,
    )
    assert resp.status_code == 200
    data = resp.json()
    rx_id = data["prescription"]["prescription_id"]

    # Draft should NOT be in pending
    resp = client.get("/pharmacy/pending", headers=pharmacist_headers)
    pending_ids = [p["prescription_id"] for p in resp.json()["pending"]]
    assert rx_id not in pending_ids, "Draft must not appear in pharmacy pending"

    # Approve
    resp = client.post(
        "/doctor/approve",
        json={"prescription_id": rx_id},
        headers=doctor_headers,
    )
    assert resp.status_code == 200

    # Now should be in pending
    resp = client.get("/pharmacy/pending", headers=pharmacist_headers)
    pending_ids = [p["prescription_id"] for p in resp.json()["pending"]]
    assert rx_id in pending_ids, "Approved prescription must appear in pharmacy pending"

    # Get initial stock for the medicine
    resp = client.get("/inventory", headers=pharmacist_headers)
    inv = {m["medicine_name"]: m["quantity"] for m in resp.json()["inventory"]}
    medicine = data["prescription"]["medicine_name"]
    initial_stock = inv.get(medicine, 0)

    # Dispense
    resp = client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers=pharmacist_headers,
    )
    assert resp.status_code == 200

    if initial_stock > 0:
        resp = client.get("/inventory", headers=pharmacist_headers)
        inv_after = {m["medicine_name"]: m["quantity"] for m in resp.json()["inventory"]}
        assert inv_after.get(medicine, 0) == initial_stock - 1, "Stock should decrement by 1"


def test_stock_decrement_on_dispense(client, doctor_headers, pharmacist_headers):
    """Verify that dispensing reduces stock by exactly 1."""
    resp = client.post(
        "/doctor/visit",
        json={"patient_id": "test_stock", "symptoms": "fever", "use_memory": False},
        headers=doctor_headers,
    )
    rx_id = resp.json()["prescription"]["prescription_id"]
    medicine = resp.json()["prescription"]["medicine_name"]

    client.post(
        "/doctor/approve",
        json={"prescription_id": rx_id},
        headers=doctor_headers,
    )

    resp = client.get("/inventory", headers=pharmacist_headers)
    before = {m["medicine_name"]: m["quantity"] for m in resp.json()["inventory"]}
    stock_before = before.get(medicine, 0)

    client.post(
        "/pharmacy/dispense",
        json={"prescription_id": rx_id},
        headers=pharmacist_headers,
    )

    resp = client.get("/inventory", headers=pharmacist_headers)
    after = {m["medicine_name"]: m["quantity"] for m in resp.json()["inventory"]}
    stock_after = after.get(medicine, 0)

    if stock_before > 0:
        assert stock_after == stock_before - 1, f"Expected {stock_before - 1}, got {stock_after}"


def test_llm_fallback_no_500(client, doctor_headers):
    """In DEMO_MODE (no Groq key), visit should succeed with fallback rule engine, never 500."""
    resp = client.post(
        "/doctor/visit",
        json={"patient_id": "test_fallback", "symptoms": "cough and sore throat", "use_memory": True},
        headers=doctor_headers,
    )
    assert resp.status_code == 200, f"Should not return 500; got {resp.status_code}: {resp.text}"
    data = resp.json()
    assert "prescription" in data
    assert data["prescription"]["medicine_name"], "Fallback should still produce a medicine name"


def test_patient_summary_demo_fallback(client, doctor_headers):
    """In DEMO_MODE, /patient/{id}/summary should return a safe message, not crash."""
    resp = client.get("/patient/test_p1/summary", headers=doctor_headers)
    assert resp.status_code == 200
    data = resp.json()
    assert "summary" in data
    assert "patient_id" in data
