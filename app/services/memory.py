"""
Hindsight memory service — delegates to typed HindsightMemoryProvider.

In DEMO_MODE (no Hindsight API key) all calls are graceful no-ops that
return empty results.
"""
import hashlib
import logging

from app.config import settings
from app.db import is_seed_key_done, mark_seed_key_done
from app.integrations.hindsight_provider import hindsight_provider

log = logging.getLogger("clinic.memory")


def _pid_ref(patient_id: str) -> str:
    digest = hashlib.sha256(patient_id.encode("utf-8")).hexdigest()[:8]
    return f"pid:{digest}(len={len(patient_id)})"


async def recall_patient(patient_id: str, query: str) -> tuple[str, bool]:
    """Recall relevant memories for a patient from Hindsight."""
    if not settings.hindsight_configured:
        log.info("🔍 RECALL  │ DEMO_MODE — Hindsight not configured, returning empty")
        return "", False
    return await hindsight_provider.recall(patient_id, query)


async def retain_patient(patient_id: str, content: str, context: str) -> None:
    """Store information into Hindsight for a patient. No-op in DEMO_MODE."""
    if not settings.hindsight_configured:
        log.info(
            "💾 RETAIN  │ DEMO_MODE — skipped │ %s │ context=%s",
            _pid_ref(patient_id), context,
        )
        return
    await hindsight_provider.retain(patient_id, content, context)


async def _seed_one_patient(
    bank_id: str,
    name: str,
    seed_items: list[tuple[str, str]],
) -> None:
    """Idempotent bank seeding guarded by seeded_patients markers."""
    if not settings.hindsight_configured:
        log.info("🧠 DEMO_MODE — seed skipped for %s", bank_id)
        return

    h = hindsight_provider._client()
    try:
        try:
            await h.acreate_bank(bank_id=bank_id, name=name)
            log.info("🧠 Bank created for %s", bank_id)
        except Exception as exc:
            err = str(exc).lower()
            if "already exists" in err or "conflict" in err or "409" in err:
                log.info("🧠 Bank already existed for %s — skipping create", bank_id)
            else:
                log.warning(
                    "⚠️  create_bank for %s raised unexpected error (type=%s)",
                    bank_id, type(exc).__name__,
                )

        for label, content in seed_items:
            seed_key = f"{bank_id}:{label}"
            if is_seed_key_done(seed_key):
                log.info("🧠 Seed skipped  %s:%s — already retained", bank_id, label)
            else:
                try:
                    await h.aretain(bank_id=bank_id, content=content, context="doctor_visit")
                    mark_seed_key_done(seed_key)
                    log.info("🧠 Seed retained %s:%s", bank_id, label)
                except Exception as exc:
                    log.warning(
                        "⚠️  retain seed %s:%s raised error (type=%s)",
                        bank_id, label, type(exc).__name__,
                    )
    finally:
        await h.aclose()


async def seed_patient_memory() -> None:
    """Seed Hindsight banks for demo patients on startup (idempotent)."""
    await _seed_one_patient(
        bank_id="patient_001",
        name="Patient Rajesh Kumar",
        seed_items=[
            (
                "visit_2026_08_10",
                "Patient Rajesh Kumar, age 54. Visited 2026-08-10. "
                "Elevated fasting glucose 168 mg/dL and fatigue. "
                "Diagnosed Type 2 Diabetes Mellitus. "
                "Prescribed Metformin 500mg twice daily. "
                "Known penicillin allergy (hives after Amoxicillin in 2019). "
                "No other medications.",
            ),
            (
                "followup_2026_09_01",
                "Follow-up 2026-09-01. Fasting glucose improved to 142 mg/dL on Metformin. "
                "Mild throat discomfort, no fever. Continue monitoring.",
            ),
        ],
    )

    await _seed_one_patient(
        bank_id="patient_002",
        name="Patient Meera Iyer",
        seed_items=[
            (
                "visit_2026_09_20",
                "Patient Meera Iyer, age 29. Visited 2026-09-20. BP 148/94. "
                "Diagnosed Stage 1 Hypertension. "
                "Prescribed Lisinopril 5mg once daily. "
                "No known drug allergies.",
            ),
        ],
    )

    await _seed_one_patient(
        bank_id="patient_003",
        name="Patient Demo New",
        seed_items=[],
    )
    log.info("🧠 patient_003 bank ready — no prior history (new-patient demo)")
