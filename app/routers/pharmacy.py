"""
Pharmacy endpoints.
  GET  /pharmacy/pending  — doctor + pharmacist + owner (read APPROVED prescriptions)
  POST /pharmacy/dispense — pharmacist only (strict request-bound idempotency, atomic FOR UPDATE, multi-item ledger, outbox)

Every dispense (normal, idempotent replay, out-of-stock block, or refill attempt) is audited.
"""
import datetime
import json
import logging
import re
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException

from app.domain.prescription import (
    InsufficientStockError,
    InvalidStateTransitionError,
    OptimisticLockError,
    PrescriptionStatus,
    validate_transition,
)
from app.infrastructure.unit_of_work import UnitOfWork
from app.models import DispenseRequest
from app.repositories.inventory_repository import compute_request_hash
from app.services.auth import require_role
from app.services.memory import recall_patient
from app.services.metrics import record_dispense_conflict, record_safety_block

log = logging.getLogger("clinic.pharmacy")
router = APIRouter(prefix="/pharmacy", tags=["pharmacy"])

_IDEMPOTENCY_KEY_RE = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


@router.get("/pending")
async def pharmacy_pending(
    user: dict = Depends(require_role("doctor", "pharmacist", "owner")),
):
    """Return doctor-approved prescriptions waiting for dispensing in the active tenant."""
    with UnitOfWork(organization_id=user["organization_id"]) as uow:
        rows = uow.prescriptions.list_by_status(PrescriptionStatus.APPROVED)
    return {"pending": rows}


@router.post("/dispense")
async def pharmacy_dispense(
    req: DispenseRequest,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    user: dict = Depends(require_role("pharmacist")),
):
    if idempotency_key is not None:
        cleaned_key = idempotency_key.strip()
        if not _IDEMPOTENCY_KEY_RE.match(cleaned_key):
            raise HTTPException(422, "Invalid Idempotency-Key header format")
        idem_key = cleaned_key
    else:
        idem_key = f"dispense:{req.prescription_id}"

    request_hash = compute_request_hash(
        operation="pharmacy.dispense",
        prescription_id=req.prescription_id,
        payload=req.model_dump(),
    )

    org_id = user["organization_id"]
    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        # 1. Reserve idempotency key transactionally (request-bound fingerprint check)
        reserved, existing = uow.inventory.reserve_idempotency_key(
            key=idem_key,
            operation="pharmacy.dispense",
            prescription_id=req.prescription_id,
            request_hash=request_hash,
        )
        if not reserved:
            uow.rollback()
            if existing is None:
                record_dispense_conflict()
                raise HTTPException(409, "Idempotency key conflict")
            if (
                existing["operation"] != "pharmacy.dispense"
                or existing["prescription_id"] != req.prescription_id
                or existing["request_hash"] != request_hash
            ):
                record_dispense_conflict()
                raise HTTPException(
                    status_code=409,
                    detail="Idempotency key already used for a different request",
                )
            if existing["status"] != "completed" or not existing["response_json"]:
                record_dispense_conflict()
                raise HTTPException(
                    status_code=409,
                    detail="Request with this Idempotency-Key is already in progress",
                )
            replayed_resp = dict(json.loads(existing["response_json"]))
            replayed_resp["replayed"] = True
            return replayed_resp

        # 2. Load prescription and validate state machine transition (scoped to org_id)
        rx = uow.prescriptions.get_by_id(req.prescription_id)
        if not rx:
            uow.rollback()
            raise HTTPException(404, "Prescription not found")

        patient_id = rx["patient_id"]
        medicine_name = rx["medicine_name"]
        dosage = rx["dosage"]

        if rx["status"] == PrescriptionStatus.DISPENSED.value:
            uow.rollback()
            record_dispense_conflict()
            with UnitOfWork(immediate_write=True, organization_id=org_id) as audit_uow:
                audit_uow.add_audit(
                    actor=user["username"],
                    role=user["role"],
                    action="refill_attempted",
                    entity="prescription",
                    entity_id=req.prescription_id,
                    details={"patient_id": patient_id, "medicine": medicine_name},
                )
                audit_uow.commit()
            raise HTTPException(409, "Prescription already dispensed")

        try:
            validate_transition(rx["status"], PrescriptionStatus.DISPENSED)
        except InvalidStateTransitionError as exc:
            uow.rollback()
            record_dispense_conflict()
            raise HTTPException(409, str(exc)) from exc

        # 3. Atomically lock & decrement inventory across ALL persisted items
        # Sort deterministically by (medicine_name, item_id) to prevent lock-order deadlocks.
        rx_items: list[dict[str, Any]] = list(
            rx.get("items")
            or [
                {
                    "item_id": f"{req.prescription_id}_item_00",
                    "medicine_name": medicine_name,
                    "dosage": dosage,
                }
            ]
        )
        sorted_items = sorted(
            rx_items,
            key=lambda it: (str(it["medicine_name"]), str(it["item_id"])),
        )
        remaining_by_item: dict[str, tuple[int, int]] = {}
        try:
            for it in sorted_items:
                item_med = str(it["medicine_name"])
                item_id = str(it["item_id"])
                mov_key = idem_key if len(sorted_items) == 1 else f"{idem_key}:{item_id}"
                new_qty, threshold = uow.inventory.lock_and_decrement(
                    medicine_name=item_med,
                    prescription_id=req.prescription_id,
                    idempotency_key=mov_key,
                    actor=user["username"],
                )
                remaining_by_item[item_id] = (new_qty, threshold)
        except InsufficientStockError as exc:
            uow.rollback()
            record_safety_block()
            record_dispense_conflict()
            with UnitOfWork(immediate_write=True, organization_id=org_id) as audit_uow:
                audit_uow.add_audit(
                    actor=user["username"],
                    role=user["role"],
                    action="dispense_blocked_out_of_stock",
                    entity="prescription",
                    entity_id=req.prescription_id,
                    details={"patient_id": patient_id, "medicine": str(exc)},
                )
                audit_uow.commit()
            raise HTTPException(status_code=409, detail=str(exc)) from exc

        # 4. Transition prescription + all prescription_items APPROVED -> DISPENSED
        try:
            updated = uow.prescriptions.transition_status(
                prescription_id=req.prescription_id,
                expected_status=PrescriptionStatus.APPROVED,
                target_status=PrescriptionStatus.DISPENSED,
                expected_version=int(rx["version"]),
            )
        except (InvalidStateTransitionError, OptimisticLockError) as exc:
            uow.rollback()
            record_dispense_conflict()
            raise HTTPException(409, str(exc)) from exc

        low_warnings: list[str] = []
        dispensed_items: list[dict[str, Any]] = []
        for it in rx_items:
            item_id = str(it["item_id"])
            item_med = str(it["medicine_name"])
            item_dose = str(it["dosage"])
            qty_left, threshold = remaining_by_item[item_id]
            dispensed_items.append(
                {
                    "item_id": item_id,
                    "medicine_name": item_med,
                    "dosage": item_dose,
                    "remaining_stock": qty_left,
                }
            )
            if qty_left <= threshold:
                low_warnings.append(
                    f"⚠️ Low stock: {item_med} — {qty_left} remaining (threshold: {threshold})"
                )
                uow.outbox.enqueue(
                    event_type="alert.low_stock",
                    aggregate_id=req.prescription_id,
                    idempotency_key=f"low_stock:{req.prescription_id}:{item_id}",
                    payload={"medicine_name": item_med, "remaining": qty_left},
                )

        stock_warning: str | None = "; ".join(low_warnings) if low_warnings else None
        primary_qty = remaining_by_item[str(rx_items[0]["item_id"])][0]

        response_payload: dict[str, Any] = {
            "prescription_id": req.prescription_id,
            "patient_id": patient_id,
            "dispensed_medicine": medicine_name,
            "original_medicine": medicine_name,
            "dosage": dosage,
            "dispensed_items": dispensed_items,
            "status": updated["status"],
            "version": updated["version"],
            "idempotency_key": idem_key,
            "replayed": False,
            "substitution": None,
            "stock_warning": stock_warning,
            "patient_context": "",
        }
        uow.inventory.complete_idempotency_key(
            key=idem_key,
            response_payload=response_payload,
        )

        dispensed_summary = ", ".join(
            f"{it['medicine_name']} {it['dosage']}" for it in dispensed_items
        )
        uow.add_audit(
            actor=user["username"],
            role=user["role"],
            action="prescription_dispensed",
            entity="prescription",
            entity_id=req.prescription_id,
            details={
                "patient_id": patient_id,
                "medicine": medicine_name,
                "dispensed_items": dispensed_items,
                "remaining_stock": primary_qty,
                "idempotency_key": idem_key,
                "version": updated["version"],
            },
        )
        uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id=req.prescription_id,
            idempotency_key=f"dispense:{req.prescription_id}:retain",
            payload={
                "organization_id": org_id,
                "patient_id": patient_id if org_id == "clinic_default" else f"{org_id}:{patient_id}",
                "content": (
                    f"Pharmacy dispensed on {datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d %H:%M')}. "
                    f"Original prescription: {dispensed_summary}. Dispensed as prescribed."
                ),
                "context": "pharmacy_dispense",
            },
        )
        uow.commit()

    log.info("💊 DISPENSED │ %s │ items=%d │ remaining=%d", medicine_name, len(dispensed_items), primary_qty)

    # Best-effort recall for pharmacist UI display (does not affect committed replay payload)
    patient_context = ""
    try:
        history_text, _ = await recall_patient(patient_id, "latest prescription and history")
        patient_context = history_text
    except Exception:
        pass

    live_response = dict(response_payload)
    live_response["patient_context"] = patient_context
    return live_response
