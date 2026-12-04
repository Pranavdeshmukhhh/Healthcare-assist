"""
Doctor endpoints — require role 'doctor'.
  POST /doctor/visit    — recall history, LLM diagnosis, save draft + outbox
  POST /doctor/submit   — draft -> pending_approval (optimistic lock)
  POST /doctor/approve  — draft|pending_approval -> approved + outbox
  POST /doctor/reject   — draft|pending_approval -> rejected + outbox
  POST /doctor/cancel   — approved -> cancelled + outbox

Every state transition uses UnitOfWork, explicit state machine validation,
optimistic locking (`version`), append-only `audit_log`, and transactional `outbox_events`.
"""
import asyncio
import datetime
import logging
import uuid
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from app.domain.prescription import (
    InvalidStateTransitionError,
    OptimisticLockError,
    PrescriptionStatus,
    validate_transition,
)
from app.infrastructure.unit_of_work import UnitOfWork
from app.models import (
    ApproveRequest,
    CancelRequest,
    RejectRequest,
    SubmitRequest,
    VisitRequest,
)
from app.repositories.patient_repository import merge_unique, parse_json_list
from app.services.auth import require_role
from app.services.drug_lookup import lookup_drug_online
from app.services.llm import groq_chat, groq_chat_async, parse_llm_json
from app.services.memory import recall_patient
from app.services.metrics import record_safety_block
from app.services.rate_limit import rate_limit
from app.services.safety import (
    Finding,
    FindingType,
    check_prescription,
    extract_allergies_from_memory,
    findings_summary,
    has_blocking_findings,
)

log = logging.getLogger("clinic.doctor")
router = APIRouter(prefix="/doctor", tags=["doctor"])

_DEFAULT_GROQ_CHAT = groq_chat
_LLM_THREAD_SEMAPHORE = asyncio.Semaphore(8)


async def _call_llm(system_prompt: str, user_prompt: str) -> str:
    """Use non-blocking AsyncGroq by default; offload monkeypatched sync `groq_chat` safely."""
    if groq_chat is not _DEFAULT_GROQ_CHAT:
        async with _LLM_THREAD_SEMAPHORE:
            return await asyncio.to_thread(groq_chat, system_prompt, user_prompt)
    return await groq_chat_async(system_prompt, user_prompt)


# ── POST /doctor/visit ───────────────────────────────────────────────────────

@router.post("/visit")
@rate_limit("30/minute")
async def doctor_visit(
    request: Request,
    req: VisitRequest,
    user: dict = Depends(require_role("doctor")),
):
    org_id = user["organization_id"]
    patient_id = req.patient_id.strip()
    symptoms = req.symptoms.strip()
    notes = (req.notes or "").strip()
    memory_bank_id = patient_id if org_id == "clinic_default" else f"{org_id}:{patient_id}"

    # ── Step 1: Recall patient history ──────────────────────────────────────
    history_text = ""
    is_new_patient = False
    memory_used = "Memory disabled (use_memory=false)"
    memory_degraded = False
    memory_warnings: list[str] = []

    if req.use_memory:
        try:
            history_text, is_new_patient = await recall_patient(memory_bank_id, symptoms)
            if is_new_patient:
                memory_used = "No prior history — first visit (new patient bank created)"
            elif not history_text:
                memory_used = "Bank exists but no relevant memories found for this query"
            else:
                memory_used = history_text
        except Exception as exc:
            memory_degraded = True
            memory_warnings.append(
                "Patient history recall failed; verify prior diagnoses manually."
            )
            memory_used = "Memory recall unavailable (degraded)"
            log.warning(
                "event=memory_recall_degraded stage=primary err_type=%s",
                type(exc).__name__,
            )

    # -- Step 1b: Recall allergies & current medications ---------------------
    allergy_info = ""
    if req.use_memory:
        try:
            allergy_text, _ = await recall_patient(
                memory_bank_id,
                "allergies, drug allergies, current medications, adverse reactions",
            )
            allergy_info = allergy_text
        except Exception as exc:
            memory_degraded = True
            memory_warnings.append(
                "Patient allergy & medication memory recall failed; verify documented allergies manually."
            )
            log.warning(
                "event=memory_recall_degraded stage=secondary err_type=%s",
                type(exc).__name__,
            )

    # -- Step 1c: Build allergy + current_meds lists for safety checker -------
    with UnitOfWork(organization_id=org_id) as uow:
        stored_allergies, stored_meds = uow.patients.get_profile(patient_id)

    known_allergies = merge_unique(stored_allergies, req.patient_allergies)
    if allergy_info:
        known_allergies = merge_unique(known_allergies, extract_allergies_from_memory(allergy_info))
    known_meds = merge_unique(stored_meds, req.current_meds)

    # -- Step 2: Build LLM prompt with safety context (patient_id never sent) --
    history_block = (
        f"PATIENT HISTORY:\n{history_text}"
        if history_text
        else "PATIENT HISTORY: No prior history — this is the patient's first visit."
    )
    allergy_block = (
        f"\n\nKNOWN ALLERGIES & CURRENT MEDICATIONS:\n{allergy_info}"
        if allergy_info else ""
    )

    system_prompt = (
        "You are a terse clinical decision-support system. "
        "Return ONLY valid JSON, no markdown, no preamble, no extra fields. "
        "Use standard abbreviations (BD, OD, TDS, PRN).\n"
        "Schema (obey word limits strictly):\n"
        '{\n'
        '  "alert": "one sentence, ONLY allergy/interaction/safety conflicts, max 20 words. Empty string if none",\n'
        '  "summary": "one sentence: likely diagnosis and why, max 25 words",\n'
        '  "prescription": [{"drug": "", "dose": "", "frequency": "", "duration": ""}],\n'
        '  "memory_used": ["max 4 short facts from history, max 8 words each, e.g. Penicillin allergy (2022)"],\n'
        '  "advice": ["max 3 bullets, max 10 words each"],\n'
        '  "follow_up": "max 12 words"\n'
        '}\n'
        "Do NOT prescribe a drug the patient is allergic to."
    )
    user_prompt = (
        f"{history_block}{allergy_block}\n\n"
        f"CURRENT SYMPTOMS: {symptoms}\n"
        f"DOCTOR'S NOTES: {notes or 'None'}"
    )

    raw_response = await _call_llm(system_prompt, user_prompt)

    try:
        parsed_json = parse_llm_json(raw_response)
        if not isinstance(parsed_json, dict):
            raise ValueError("LLM response must be a JSON object")
        ai_result: dict[str, Any] = parsed_json
    except Exception:
        ai_result = {
            "summary": raw_response[:300],
            "prescription": [{"drug": "Unknown", "dose": "See notes", "frequency": "", "duration": ""}],
            "alert": "",
            "memory_used": [],
            "advice": [],
            "follow_up": "",
        }

    # -- Normalise prescription from new structured format --------------------
    rx_list = ai_result.get("prescription", [])
    normalized_items: list[dict[str, str]] = []
    if isinstance(rx_list, list) and len(rx_list) > 0:
        for item in rx_list:
            if not isinstance(item, dict):
                continue
            drug_val = str(item.get("drug", "")).strip()
            if not drug_val:
                continue
            dose_val = " ".join(filter(None, [
                str(item.get("dose", "")).strip(),
                str(item.get("frequency", "")).strip(),
                str(item.get("duration", "")).strip(),
            ])) or "As directed"
            normalized_items.append({"medicine_name": drug_val, "dosage": dose_val})

    if not normalized_items:
        fallback_med = str(ai_result.get("medicine_name", "Unknown")).strip() or "Unknown"
        fallback_dose = str(ai_result.get("dosage", "As directed")).strip() or "As directed"
        normalized_items = [{"medicine_name": fallback_med, "dosage": fallback_dose}]

    medicine_name = normalized_items[0]["medicine_name"]
    dosage = normalized_items[0]["dosage"]
    proposed_drugs = [it["medicine_name"] for it in normalized_items]

    # -- Step 3: Full safety check across ALL proposed medicines --------------
    safety_findings: list[Finding] = check_prescription(
        patient_allergies=known_allergies,
        current_meds=known_meds,
        proposed_items=proposed_drugs,
    )

    external_drug_info: dict[str, Any] | None = None
    not_in_kb_finding = next(
        (f for f in safety_findings if f.type == FindingType.NOT_IN_KB), None
    )
    if not_in_kb_finding is not None:
        try:
            external_drug_info = await lookup_drug_online(not_in_kb_finding.drug)
        except Exception as exc:
            log.warning("External drug lookup enrichment failed: %s", type(exc).__name__)

    if safety_findings:
        rule_alert: str = findings_summary(safety_findings)
    elif ai_result.get("alert"):
        rule_alert = str(ai_result["alert"])
    else:
        rule_alert = ""

    rule_warning = rule_alert or None

    # -- Step 4: Atomic UoW (draft rx + patient_profile + audit + outbox) -----
    rx_id = f"rx_{uuid.uuid4().hex[:8]}"
    now_iso = datetime.datetime.now(datetime.UTC).isoformat()

    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        created_rx = uow.prescriptions.create(
            prescription_id=rx_id,
            patient_id=patient_id,
            medicine_name=medicine_name,
            dosage=dosage,
            notes=str(ai_result.get("instructions", "")),
            created_at=now_iso,
            allergies=known_allergies,
            current_meds=known_meds,
            status=PrescriptionStatus.DRAFT,
            items=normalized_items,
        )
        uow.patients.upsert_profile(patient_id, known_allergies, known_meds)
        uow.add_audit(
            actor=user["username"],
            role=user["role"],
            action="visit_created",
            entity="prescription",
            entity_id=rx_id,
            details={
                "patient_id": patient_id,
                "medicine": medicine_name,
                "medicines": proposed_drugs,
                "safety_findings": len(safety_findings),
                "has_blocking": has_blocking_findings(safety_findings),
            },
        )
        if req.use_memory:
            summary_text = ai_result.get("summary", ai_result.get("diagnosis", "N/A"))
            visit_content = (
                f"Visit on {datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d')}. "
                f"Symptoms: {symptoms}. "
                f"{'Doctor notes: ' + notes + '. ' if notes else ''}"
                f"AI suggested diagnosis: {summary_text}. "
                f"Awaiting doctor approval before prescription is finalised."
            )
            uow.outbox.enqueue(
                event_type="hindsight.retain",
                aggregate_id=rx_id,
                idempotency_key=f"visit:{rx_id}:retain",
                payload={
                    "organization_id": org_id,
                    "patient_id": memory_bank_id,
                    "content": visit_content,
                    "context": "doctor_visit",
                },
            )
        uow.commit()

    return {
        "prescription": {
            "prescription_id": created_rx["prescription_id"],
            "patient_id": created_rx["patient_id"],
            "medicine_name": created_rx["medicine_name"],
            "dosage": created_rx["dosage"],
            "notes": created_rx["notes"],
            "status": created_rx["status"],
            "version": created_rx["version"],
            "items": created_rx["items"],
        },
        "alert": rule_alert,
        "summary": ai_result.get("summary", ai_result.get("diagnosis", "")),
        "rx": rx_list if isinstance(rx_list, list) else [],
        "memory_facts": ai_result.get("memory_used", []),
        "advice": ai_result.get("advice", []),
        "follow_up": ai_result.get("follow_up", ""),
        "raw_reasoning": ai_result.get("reasoning", raw_response[:400]),
        "ai_diagnosis": ai_result.get("summary", ai_result.get("diagnosis", "")),
        "ai_reasoning": ai_result.get("reasoning", ""),
        "warning": rule_warning,
        "safety_findings": [f.to_dict() for f in safety_findings],
        "has_blocking_findings": has_blocking_findings(safety_findings),
        "external_drug_info": external_drug_info,
        "memory_used": memory_used,
        "memory_degraded": memory_degraded,
        "memory_warnings": memory_warnings,
        "is_new_patient": is_new_patient,
        "use_memory": req.use_memory,
    }


# ── POST /doctor/submit ──────────────────────────────────────────────────────

@router.post("/submit")
async def doctor_submit(
    req: SubmitRequest,
    user: dict = Depends(require_role("doctor")),
):
    """Transition DRAFT -> PENDING_APPROVAL with optimistic locking."""
    with UnitOfWork(immediate_write=True, organization_id=user["organization_id"]) as uow:
        rx = uow.prescriptions.get_by_id(req.prescription_id)
        if not rx:
            raise HTTPException(404, "Prescription not found")

        exp_ver = req.expected_version if req.expected_version is not None else int(rx["version"])
        try:
            updated = uow.prescriptions.transition_status(
                prescription_id=req.prescription_id,
                expected_status=rx["status"],
                target_status=PrescriptionStatus.PENDING_APPROVAL,
                expected_version=exp_ver,
            )
        except (InvalidStateTransitionError, OptimisticLockError) as exc:
            uow.rollback()
            raise HTTPException(409, str(exc)) from exc

        uow.add_audit(
            actor=user["username"],
            role=user["role"],
            action="prescription_submitted",
            entity="prescription",
            entity_id=req.prescription_id,
            details={"patient_id": rx["patient_id"], "version": updated["version"]},
        )
        uow.commit()

    return {
        "prescription_id": updated["prescription_id"],
        "patient_id": updated["patient_id"],
        "status": updated["status"],
        "version": updated["version"],
    }


# ── POST /doctor/approve ─────────────────────────────────────────────────────

@router.post("/approve")
async def doctor_approve(
    req: ApproveRequest,
    user: dict = Depends(require_role("doctor")),
):
    """
    Transition DRAFT -> PENDING_APPROVAL -> APPROVED (or PENDING_APPROVAL -> APPROVED)
    with safety-gate enforcement, optimistic concurrency, audit, and outbox.
    """
    org_id = user["organization_id"]
    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        rx = uow.prescriptions.get_by_id(req.prescription_id)
        if not rx:
            raise HTTPException(404, "Prescription not found")

        current_status = rx["status"]
        current_version = int(rx["version"])
        if req.expected_version is not None and req.expected_version != current_version:
            raise HTTPException(
                409,
                f"Version conflict on '{req.prescription_id}': expected {req.expected_version}, got {current_version}",
            )

        if current_status not in (
            PrescriptionStatus.DRAFT.value,
            PrescriptionStatus.PENDING_APPROVAL.value,
        ):
            raise HTTPException(
                409, f"Cannot approve a prescription with status '{current_status}'"
            )

        patient_id = rx["patient_id"]
        original_med = rx["medicine_name"]
        original_dosage = rx["dosage"]
        persisted_items = rx.get("items") or [
            {"medicine_name": original_med, "dosage": original_dosage}
        ]
        if req.items:
            final_items = [
                {
                    "medicine_name": it.medicine_name.strip(),
                    "dosage": it.dosage.strip() or "As directed",
                }
                for it in req.items
                if it.medicine_name.strip()
            ]
        else:
            final_items = [
                {
                    "medicine_name": str(it["medicine_name"]),
                    "dosage": str(it["dosage"]),
                }
                for it in persisted_items
            ]
            if req.medicine_name and req.medicine_name.strip():
                final_items[0]["medicine_name"] = req.medicine_name.strip()
            if req.dosage and req.dosage.strip():
                final_items[0]["dosage"] = req.dosage.strip()

        if not final_items:
            final_items = [{"medicine_name": original_med, "dosage": original_dosage}]

        final_medicine = final_items[0]["medicine_name"]
        final_dosage = final_items[0]["dosage"]
        rx_allergies = parse_json_list(rx["allergies_json"])
        rx_meds = parse_json_list(rx["current_meds_json"])

        profile_allergies, profile_meds = uow.patients.get_profile(patient_id)
        merged_allergies = merge_unique(
            merge_unique(profile_allergies, rx_allergies), req.patient_allergies
        )
        merged_meds = merge_unique(
            merge_unique(profile_meds, rx_meds), req.current_meds
        )

        gate_findings = check_prescription(
            patient_allergies=merged_allergies,
            current_meds=merged_meds,
            proposed_items=[it["medicine_name"] for it in final_items],
        )
        blocking = [f for f in gate_findings if f.is_blocking()]
        major_findings = [f for f in gate_findings if f.is_major()]
        override_reason = (req.override_reason or "").strip()
        if blocking and len(override_reason) < 10:
            uow.rollback()
            record_safety_block()
            raise HTTPException(
                status_code=409,
                detail=(
                    "Approval blocked: contraindicated safety finding present. "
                    "Provide 'override_reason' (at least 10 characters) to proceed. "
                    f"Findings: {[f.to_dict() for f in blocking]}"
                ),
            )
        if major_findings and not req.acknowledge_major and len(override_reason) < 10:
            uow.rollback()
            record_safety_block()
            raise HTTPException(
                status_code=409,
                detail=(
                    "Approval requires explicit acknowledgement of major safety finding(s): "
                    "set acknowledge_major=true or provide override_reason. "
                    f"Findings: {[f.to_dict() for f in major_findings]}"
                ),
            )

        if req.patient_allergies or req.current_meds:
            uow.patients.upsert_profile(patient_id, merged_allergies, merged_meds)

        try:
            if current_status == PrescriptionStatus.DRAFT.value:
                step1 = uow.prescriptions.transition_status(
                    prescription_id=req.prescription_id,
                    expected_status=PrescriptionStatus.DRAFT,
                    target_status=PrescriptionStatus.PENDING_APPROVAL,
                    expected_version=current_version,
                )
                next_ver = int(step1["version"])
                next_status = PrescriptionStatus.PENDING_APPROVAL
            else:
                next_ver = current_version
                next_status = PrescriptionStatus.PENDING_APPROVAL

            updated = uow.prescriptions.transition_status(
                prescription_id=req.prescription_id,
                expected_status=next_status,
                target_status=PrescriptionStatus.APPROVED,
                expected_version=next_ver,
                medicine_name=final_medicine,
                dosage=final_dosage,
                allergies=merged_allergies,
                current_meds=merged_meds,
                items_override=final_items if req.items else None,
            )
        except (InvalidStateTransitionError, OptimisticLockError) as exc:
            uow.rollback()
            raise HTTPException(409, str(exc)) from exc

        if override_reason:
            action = "prescription_contraindicated_override"
        elif final_medicine != original_med or final_dosage != original_dosage or req.items:
            action = "prescription_override"
        else:
            action = "prescription_approved"

        approved_summary = ", ".join(
            f"{it['medicine_name']} {it['dosage']}" for it in updated["items"]
        )
        uow.add_audit(
            actor=user["username"],
            role=user["role"],
            action=action,
            entity="prescription",
            entity_id=req.prescription_id,
            details={
                "patient_id": patient_id,
                "medicine": final_medicine,
                "dosage": final_dosage,
                "items": updated["items"],
                "original_medicine": original_med,
                "override_reason": override_reason or None,
                "blocking_findings": len(blocking),
                "major_findings": len(major_findings),
                "major_acknowledged": bool(
                    major_findings and (req.acknowledge_major or len(override_reason) >= 10)
                ),
                "version": updated["version"],
            },
        )
        uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id=req.prescription_id,
            idempotency_key=f"approve:{req.prescription_id}:v{updated['version']}",
            payload={
                "organization_id": org_id,
                "patient_id": patient_id if org_id == "clinic_default" else f"{org_id}:{patient_id}",
                "content": (
                    f"Dr {user['username']} approved prescription: {approved_summary}. "
                    f"Sent to pharmacy on {datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d %H:%M')}."
                ),
                "context": "doctor_approved",
            },
        )
        uow.commit()

    log.info("✅ %s │ rx=%s │ v=%d", action.upper(), req.prescription_id, updated["version"])

    return {
        "prescription_id": req.prescription_id,
        "patient_id": patient_id,
        "medicine_name": final_medicine,
        "dosage": final_dosage,
        "items": updated["items"],
        "status": updated["status"],
        "version": updated["version"],
        "message": "Prescription approved and sent to pharmacy.",
    }


# ── POST /doctor/reject ──────────────────────────────────────────────────────

@router.post("/reject")
async def doctor_reject(
    req: RejectRequest,
    user: dict = Depends(require_role("doctor")),
):
    org_id = user["organization_id"]
    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        rx = uow.prescriptions.get_by_id(req.prescription_id)
        if not rx:
            raise HTTPException(404, "Prescription not found")

        exp_ver = req.expected_version if req.expected_version is not None else int(rx["version"])
        try:
            validate_transition(rx["status"], PrescriptionStatus.REJECTED)
            updated = uow.prescriptions.transition_status(
                prescription_id=req.prescription_id,
                expected_status=rx["status"],
                target_status=PrescriptionStatus.REJECTED,
                expected_version=exp_ver,
            )
        except (InvalidStateTransitionError, OptimisticLockError) as exc:
            uow.rollback()
            raise HTTPException(409, str(exc)) from exc

        patient_id = rx["patient_id"]
        medicine_name = rx["medicine_name"]

        uow.add_audit(
            actor=user["username"],
            role=user["role"],
            action="prescription_rejected",
            entity="prescription",
            entity_id=req.prescription_id,
            details={
                "patient_id": patient_id,
                "medicine": medicine_name,
                "version": updated["version"],
            },
        )
        uow.outbox.enqueue(
            event_type="hindsight.retain",
            aggregate_id=req.prescription_id,
            idempotency_key=f"reject:{req.prescription_id}:v{updated['version']}",
            payload={
                "organization_id": org_id,
                "patient_id": patient_id if org_id == "clinic_default" else f"{org_id}:{patient_id}",
                "content": (
                    f"Suggestion rejected by Dr {user['username']}: {medicine_name}. "
                    f"Rejected on {datetime.datetime.now(datetime.UTC).strftime('%Y-%m-%d %H:%M')}."
                ),
                "context": "doctor_rejected",
            },
        )
        uow.commit()

    log.info("🚫 REJECTED │ rx=%s │ v=%d", req.prescription_id, updated["version"])

    return {
        "prescription_id": req.prescription_id,
        "patient_id": patient_id,
        "medicine_name": medicine_name,
        "status": updated["status"],
        "version": updated["version"],
        "message": "Prescription rejected.",
    }


# ── POST /doctor/cancel ──────────────────────────────────────────────────────

@router.post("/cancel")
async def doctor_cancel(
    req: CancelRequest,
    user: dict = Depends(require_role("doctor")),
):
    """Transition APPROVED -> CANCELLED with optimistic locking."""
    with UnitOfWork(immediate_write=True, organization_id=user["organization_id"]) as uow:
        rx = uow.prescriptions.get_by_id(req.prescription_id)
        if not rx:
            raise HTTPException(404, "Prescription not found")

        exp_ver = req.expected_version if req.expected_version is not None else int(rx["version"])
        try:
            updated = uow.prescriptions.transition_status(
                prescription_id=req.prescription_id,
                expected_status=rx["status"],
                target_status=PrescriptionStatus.CANCELLED,
                expected_version=exp_ver,
            )
        except (InvalidStateTransitionError, OptimisticLockError) as exc:
            uow.rollback()
            raise HTTPException(409, str(exc)) from exc

        uow.add_audit(
            actor=user["username"],
            role=user["role"],
            action="prescription_cancelled",
            entity="prescription",
            entity_id=req.prescription_id,
            details={
                "patient_id": rx["patient_id"],
                "medicine": rx["medicine_name"],
                "version": updated["version"],
            },
        )
        uow.commit()

    return {
        "prescription_id": req.prescription_id,
        "patient_id": rx["patient_id"],
        "status": updated["status"],
        "version": updated["version"],
    }
