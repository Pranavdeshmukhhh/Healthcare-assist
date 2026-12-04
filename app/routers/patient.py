"""
Patient summary — doctor + owner only.
  GET /patient/{patient_id}/summary  — Hindsight reflect via typed provider
"""
import hashlib
import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path

from app.config import settings
from app.infrastructure.unit_of_work import UnitOfWork
from app.integrations.hindsight_provider import hindsight_provider
from app.models import PATIENT_ID_PATTERN
from app.services.auth import require_role
from app.services.llm import groq_chat_async, parse_llm_json

log = logging.getLogger("clinic.patient")
router = APIRouter(prefix="/patient", tags=["patient"])


def _pid_ref(patient_id: str) -> str:
    digest = hashlib.sha256(patient_id.encode("utf-8")).hexdigest()[:8]
    return f"pid:{digest}(len={len(patient_id)})"


async def _condense_summary(raw_text: str) -> dict:
    """Ask Groq asynchronously to condense a verbose reflect() output into structured JSON."""
    condense_prompt = (
        "Condense this patient summary into ONLY valid JSON, no markdown:\\n"
        '{\\n'
        '  "headline": "max 20 words, one-line patient risk overview",\\n'
        '  "risks": ["max 4 bullets, max 12 words each"],\\n'
        '  "trends": ["max 3 bullets, max 12 words each"]\\n'
        '}\\n'
        "Be terse. Use clinical abbreviations."
    )
    try:
        condensed_raw = await groq_chat_async(condense_prompt, raw_text[:2000])
        parsed = parse_llm_json(condensed_raw)
        if not isinstance(parsed, dict):
            raise ValueError("Expected JSON object from LLM condense")
        result: dict[str, Any] = parsed
        return {
            "headline": result.get("headline", raw_text[:200]),
            "risks": result.get("risks", []),
            "trends": result.get("trends", []),
            "full_text": raw_text,
        }
    except Exception:
        return {
            "headline": raw_text[:200],
            "risks": [],
            "trends": [],
            "full_text": raw_text,
        }


@router.get("/{patient_id}/summary")
async def patient_summary(
    patient_id: str = Path(..., min_length=1, max_length=64, pattern=PATIENT_ID_PATTERN),
    user: dict = Depends(require_role("doctor", "owner")),
):
    org_id = user["organization_id"]
    with UnitOfWork(organization_id=org_id) as uow:
        in_org = uow.patients.patient_exists_in_org(patient_id)
    if not in_org:
        raise HTTPException(status_code=404, detail="Patient not found")

    if not settings.hindsight_configured:
        return {
            "patient_id": patient_id,
            "summary": "Memory not configured (DEMO_MODE). No prior history available.",
            "structured": {
                "headline": "No memory configured — demo mode active.",
                "risks": [],
                "trends": [],
                "full_text": "",
            },
        }

    bank_id = patient_id if org_id == "clinic_default" else f"{org_id}:{patient_id}"
    try:
        summary = await hindsight_provider.reflect(
            bank_id,
            "Summarize this patient's risk factors and recurring patterns across visits",
        )
        log.info(
            "🪞 REFLECT │ %s │ actor=%s │ summary_len=%d",
            _pid_ref(patient_id), user["username"], len(summary),
        )
        structured = await _condense_summary(summary)
        return {
            "patient_id": patient_id,
            "summary": summary,
            "structured": structured,
        }
    except Exception as exc:
        if "404" in str(exc) or "not found" in str(exc).lower():
            raise HTTPException(404, f"No memory bank found for patient {patient_id}")
        log.error("❌ Reflect error │ %s", type(exc).__name__)
        return {
            "patient_id": patient_id,
            "summary": (
                "AI summary temporarily unavailable. Please review the patient's "
                "visit history manually. (Hindsight service error)"
            ),
            "structured": {
                "headline": "Summary unavailable — Hindsight service error.",
                "risks": [],
                "trends": [],
                "full_text": "",
            },
        }
