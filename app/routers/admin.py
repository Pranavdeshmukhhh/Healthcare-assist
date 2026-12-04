"""
Admin / utility endpoints.
  GET  /inventory                — all authenticated roles
  GET  /patients                 — all authenticated roles
  GET  /medicines/lookup         — all authenticated roles; live RxNorm + OpenFDA + cache
  POST /medicines/alternatives   — doctor + pharmacist; rate-limited (LLM call)
  GET  /admin/audit              — owner only, paginated
"""
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy import func, select

from app.infrastructure.models import AuditLogModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.models import MedicineQuery
from app.services.auth import require_role
from app.services.drug_lookup import lookup_drug_online
from app.services.inventory import get_inventory_list
from app.services.llm import groq_chat_async, parse_llm_json
from app.services.rate_limit import rate_limit

log = logging.getLogger("clinic.admin")
router = APIRouter(tags=["admin"])


# ── GET /inventory ────────────────────────────────────────────────────────────

@router.get("/inventory")
async def get_inventory(
    user: dict = Depends(require_role("doctor", "pharmacist", "owner")),
):
    return {"inventory": get_inventory_list(organization_id=user["organization_id"])}


# ── GET /patients ─────────────────────────────────────────────────────────────

@router.get("/patients")
async def list_patients(
    user: dict = Depends(require_role("doctor", "pharmacist", "owner")),
):
    with UnitOfWork(organization_id=user["organization_id"]) as uow:
        patients = uow.patients.list_recent_patients(limit=50)
    return {"patients": patients}


# ── POST /medicines/alternatives ─────────────────────────────────────────────

@router.post("/medicines/alternatives")
@rate_limit("20/minute")
async def medicine_alternatives(
    request: Request,
    req: MedicineQuery,
    user: dict = Depends(require_role("doctor", "pharmacist")),
):
    medicine_name = req.medicine_name.strip()
    if not medicine_name:
        raise HTTPException(400, "medicine_name is required")

    system_msg = (
        "You are a clinical pharmacology expert. "
        "List drug alternatives concisely as a JSON array only."
    )
    prompt = (
        f'The doctor is considering prescribing "{medicine_name}".\n'
        "List the top 8 therapeutic alternatives (same drug class or same indication), "
        "including the original medicine itself.\n"
        "Respond ONLY with a raw JSON array — no markdown, no prose:\n"
        '[{"name": "Medicine Name Strength", "category": "Drug Class", "indication": "What it treats"}]'
    )

    raw = await groq_chat_async(system_msg, prompt)

    try:
        alternatives = parse_llm_json(raw)
        if not isinstance(alternatives, list):
            raise ValueError("expected a JSON array")
    except Exception:
        alternatives = [
            {"name": medicine_name, "category": "Original", "indication": "As prescribed"}
        ]

    inventory = get_inventory_list(organization_id=user["organization_id"])
    inv_map   = {item["medicine_name"].lower(): item for item in inventory}

    def _find_in_inv(name: str) -> dict | None:
        name_l = name.lower()
        if name_l in inv_map:
            return inv_map[name_l]
        base = name_l.split(" ")[0]
        for key, val in inv_map.items():
            if base and base in key:
                return val
        return None

    status_order = {"in_stock": 0, "low_stock": 1, "out_of_stock": 2, "not_stocked": 3}
    result = []
    for alt in alternatives:
        name    = alt.get("name", "")
        matched = _find_in_inv(name)
        if matched:
            qty       = matched["quantity"]
            threshold = matched["reorder_threshold"]
            status    = "in_stock" if qty > threshold else ("low_stock" if qty > 0 else "out_of_stock")
            inv_name  = matched["medicine_name"]
        else:
            qty, status, inv_name = 0, "not_stocked", None

        result.append({
            "name": name,
            "category": alt.get("category", ""),
            "indication": alt.get("indication", ""),
            "status": status,
            "quantity": qty,
            "inventory_name": inv_name,
        })

    result.sort(key=lambda x: status_order.get(x["status"], 9))
    log.info("💊 ALTERNATIVES │ medicine=%s │ results=%d", medicine_name, len(result))
    return {"medicine": medicine_name, "alternatives": result}


# ── GET /medicines/lookup ────────────────────────────────────────────────────

@router.get("/medicines/lookup")
@rate_limit("30/minute")
async def lookup_medicine(
    request: Request,
    name: str = Query(..., min_length=1, max_length=120, description="Drug generic or brand name"),
    user: dict = Depends(require_role("doctor", "pharmacist", "owner")),
):
    """Return merged local KB + cached/live NIH RxNorm & OpenFDA drug safety sheet."""
    return await lookup_drug_online(name)


# ── GET /admin/audit ──────────────────────────────────────────────────────────

@router.get("/admin/audit")
async def get_audit_log(
    user: dict = Depends(require_role("owner")),
    page: int = Query(1, ge=1, description="Page number (1-based)"),
    page_size: int = Query(50, ge=1, le=200, description="Results per page"),
):
    """
    Paginated tenant-scoped audit log — owner only.
    Returns entries in reverse-chronological order for the owner's organization.
    """
    org_id = user["organization_id"]
    offset = (page - 1) * page_size
    with UnitOfWork(organization_id=org_id) as uow:
        total = int(
            uow.session.scalar(
                select(func.count())
                .select_from(AuditLogModel)
                .where(AuditLogModel.organization_id == org_id)
            )
            or 0
        )
        rows = uow.session.scalars(
            select(AuditLogModel)
            .where(AuditLogModel.organization_id == org_id)
            .order_by(AuditLogModel.timestamp.desc(), AuditLogModel.id.desc())
            .limit(page_size)
            .offset(offset)
        ).all()

    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "items": [
            {
                "id": r.id,
                "organization_id": r.organization_id,
                "timestamp": r.timestamp,
                "actor": r.actor,
                "role": r.role,
                "action": r.action,
                "entity": r.entity,
                "entity_id": r.entity_id,
                "details_json": r.details_json,
                "prev_hash": r.prev_hash,
                "event_hash": r.event_hash,
            }
            for r in rows
        ],
    }


@router.post("/admin/outbox/replay-skipped")
async def replay_skipped_outbox_events(
    user: dict = Depends(require_role("owner")),
):
    """Transition `skipped_disabled` outbox events for the caller's organization back to `pending`."""
    org_id = user["organization_id"]
    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        replayed = uow.outbox.replay_skipped_disabled()
        uow.add_audit(
            actor=user["username"],
            role=user["role"],
            action="outbox_replay_skipped",
            entity="outbox",
            entity_id=org_id,
            details={"replayed_count": replayed},
        )
        uow.commit()
    log.info("🔁 REPLAY_SKIPPED │ org=%s │ count=%d", org_id, replayed)
    return {"organization_id": org_id, "replayed_count": replayed}
