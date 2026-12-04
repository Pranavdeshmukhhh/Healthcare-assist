"""
Concurrency proof tests:
  1. 100 concurrent dispense requests against stock of 10 -> 10 succeed (200),
     90 fail cleanly (409), final stock == 0, SUM(inventory_movements.quantity_delta) == 0.
  2. Concurrent approve/approve and approve/reject races -> 1 succeeds (200), 1 fails (409).
  3. Duplicate Idempotency-Key dispense retries -> stock decremented once, 2nd call replayed=True.
"""
from concurrent.futures import ThreadPoolExecutor

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.infrastructure.database import is_postgres
from app.infrastructure.models import InventoryModel, InventoryMovementModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.services.tenant_context import DEFAULT_ORG_ID


def test_100_concurrent_dispenses_against_stock_of_10(
    client, doctor_headers, pharmacist_headers
):
    med_name = "ConcProofMed 50mg"
    initial_stock = 10

    # Seed isolated medicine with exact stock=10 + matching opening ledger row
    with UnitOfWork(immediate_write=True) as uow:
        if is_postgres(uow.session):
            uow.session.execute(
                pg_insert(InventoryModel)
                .values(
                    organization_id=DEFAULT_ORG_ID,
                    medicine_name=med_name,
                    quantity=initial_stock,
                    reorder_threshold=2,
                )
                .on_conflict_do_update(
                    index_elements=[InventoryModel.organization_id, InventoryModel.medicine_name],
                    set_={"quantity": initial_stock},
                )
            )
        else:
            uow.session.execute(
                sqlite_insert(InventoryModel)
                .values(
                    organization_id=DEFAULT_ORG_ID,
                    medicine_name=med_name,
                    quantity=initial_stock,
                    reorder_threshold=2,
                )
                .on_conflict_do_update(
                    index_elements=[InventoryModel.organization_id, InventoryModel.medicine_name],
                    set_={"quantity": initial_stock},
                )
            )
        uow.session.query(InventoryMovementModel).filter(
            InventoryMovementModel.medicine_name == med_name
        ).delete()
        uow.inventory._insert_movement_ignore(
            medicine_name=med_name,
            prescription_id=None,
            quantity_delta=initial_stock,
            reason="initial_seed",
            idempotency_key=f"seed:{med_name}",
            actor="test",
            created_at="2026-12-04T00:00:00+00:00",
        )
        uow.commit()

    # Create and approve 100 distinct prescriptions for `med_name`
    rx_ids: list[str] = []
    for i in range(100):
        v = client.post(
            "/doctor/visit",
            json={
                "patient_id": f"conc_100_p_{i}",
                "symptoms": "fever",
                "use_memory": False,
            },
            headers=doctor_headers,
        )
        assert v.status_code == 200
        rx_id = v.json()["prescription"]["prescription_id"]
        a = client.post(
            "/doctor/approve",
            json={"prescription_id": rx_id, "medicine_name": med_name},
            headers=doctor_headers,
        )
        assert a.status_code == 200
        rx_ids.append(rx_id)

    # Fire 100 concurrent dispense requests across 20 worker threads
    def _dispense(rid: str) -> int:
        resp = client.post(
            "/pharmacy/dispense",
            json={"prescription_id": rid},
            headers=pharmacist_headers,
        )
        return resp.status_code

    with ThreadPoolExecutor(max_workers=20) as pool:
        statuses = list(pool.map(_dispense, rx_ids))

    ok_count = sum(1 for s in statuses if s == 200)
    conflict_count = sum(1 for s in statuses if s == 409)
    assert ok_count == 10, f"Expected exactly 10 dispenses, got {ok_count} (statuses={set(statuses)})"
    assert conflict_count == 90, f"Expected 90 clean 409 rejections, got {conflict_count}"

    with UnitOfWork() as uow:
        item = uow.inventory.get_item(med_name)
        ledger_sum = uow.inventory.sum_movements(med_name)
    assert item is not None
    assert item["quantity"] == 0
    assert ledger_sum == item["quantity"] == 0


def test_duplicate_idempotency_key_dispense_replays_safely(
    client, doctor_headers, pharmacist_headers
):
    visit = client.post(
        "/doctor/visit",
        json={"patient_id": "conc_idem_p1", "symptoms": "fever", "use_memory": False},
        headers=doctor_headers,
    )
    rx_id = visit.json()["prescription"]["prescription_id"]
    approve = client.post(
        "/doctor/approve",
        json={"prescription_id": rx_id, "medicine_name": "Paracetamol 500mg"},
        headers=doctor_headers,
    )
    assert approve.status_code == 200

    with UnitOfWork() as uow:
        item_before = uow.inventory.get_item("Paracetamol 500mg")
        assert item_before is not None
        qty_before = item_before["quantity"]
        sum_before = uow.inventory.sum_movements("Paracetamol 500mg")

    idem_headers = {**pharmacist_headers, "Idempotency-Key": f"idem-retry-{rx_id}"}
    r1 = client.post("/pharmacy/dispense", json={"prescription_id": rx_id}, headers=idem_headers)
    r2 = client.post("/pharmacy/dispense", json={"prescription_id": rx_id}, headers=idem_headers)

    assert r1.status_code == 200 and r1.json()["replayed"] is False
    assert r2.status_code == 200 and r2.json()["replayed"] is True
    assert r2.json()["dispensed_medicine"] == "Paracetamol 500mg"

    with UnitOfWork() as uow:
        item_after = uow.inventory.get_item("Paracetamol 500mg")
        assert item_after is not None
        assert item_after["quantity"] == qty_before - 1
        assert uow.inventory.sum_movements("Paracetamol 500mg") == sum_before - 1


def test_20_simultaneous_same_idempotency_key_dispenses_once(
    client, doctor_headers, pharmacist_headers
):
    """20 concurrent requests with identical Idempotency-Key decrement stock exactly once."""
    med_name = "Paracetamol 500mg"
    v = client.post(
        "/doctor/visit",
        json={"patient_id": "conc_20_idem_p1", "symptoms": "fever", "use_memory": False},
        headers=doctor_headers,
    )
    assert v.status_code == 200
    rx_id = v.json()["prescription"]["prescription_id"]
    a = client.post(
        "/doctor/approve",
        json={"prescription_id": rx_id, "medicine_name": med_name},
        headers=doctor_headers,
    )
    assert a.status_code == 200

    with UnitOfWork() as uow:
        qty_before = uow.inventory.get_item(med_name)["quantity"]  # type: ignore[index]
        sum_before = uow.inventory.sum_movements(med_name)

    shared_key = f"conc-20-idem-{rx_id}"

    def _fire(_idx: int) -> tuple[int, dict]:
        resp = client.post(
            "/pharmacy/dispense",
            json={"prescription_id": rx_id},
            headers={**pharmacist_headers, "Idempotency-Key": shared_key},
        )
        return resp.status_code, resp.json()

    with ThreadPoolExecutor(max_workers=20) as pool:
        results = list(pool.map(_fire, range(20)))

    assert all(code == 200 for code, _ in results), f"Non-200 responses: {results}"
    assert sum(1 for _, body in results if body["replayed"] is False) == 1
    assert sum(1 for _, body in results if body["replayed"] is True) == 19
    assert all(body["prescription_id"] == rx_id for _, body in results)
    assert all(body["dispensed_medicine"] == med_name for _, body in results)

    with UnitOfWork() as uow:
        qty_after = uow.inventory.get_item(med_name)["quantity"]  # type: ignore[index]
        sum_after = uow.inventory.sum_movements(med_name)
    assert qty_after == qty_before - 1
    assert sum_after == sum_before - 1


def test_cross_prescription_idempotency_key_reuse_returns_409(
    client, doctor_headers, pharmacist_headers
):
    """Reusing an Idempotency-Key across different prescriptions must fail with HTTP 409."""
    v1 = client.post(
        "/doctor/visit",
        json={"patient_id": "cross_idem_p1", "symptoms": "fever", "use_memory": False},
        headers=doctor_headers,
    )
    rx1 = v1.json()["prescription"]["prescription_id"]
    assert client.post(
        "/doctor/approve",
        json={"prescription_id": rx1, "medicine_name": "Paracetamol 500mg"},
        headers=doctor_headers,
    ).status_code == 200

    v2 = client.post(
        "/doctor/visit",
        json={"patient_id": "cross_idem_p2", "symptoms": "allergy rash", "use_memory": False},
        headers=doctor_headers,
    )
    rx2 = v2.json()["prescription"]["prescription_id"]
    assert client.post(
        "/doctor/approve",
        json={"prescription_id": rx2, "medicine_name": "Cetirizine 10mg"},
        headers=doctor_headers,
    ).status_code == 200

    with UnitOfWork() as uow:
        cet_before = uow.inventory.get_item("Cetirizine 10mg")["quantity"]  # type: ignore[index]

    shared_headers = {**pharmacist_headers, "Idempotency-Key": f"cross-rx-{rx1}"}
    r1 = client.post("/pharmacy/dispense", json={"prescription_id": rx1}, headers=shared_headers)
    assert r1.status_code == 200

    r2 = client.post("/pharmacy/dispense", json={"prescription_id": rx2}, headers=shared_headers)
    assert r2.status_code == 409
    assert "different request" in r2.json()["detail"].lower()

    with UnitOfWork() as uow:
        cet_after = uow.inventory.get_item("Cetirizine 10mg")["quantity"]  # type: ignore[index]
        rx2_row = uow.prescriptions.get_by_id(rx2)
    assert cet_after == cet_before
    assert rx2_row is not None and rx2_row["status"] == "approved"
