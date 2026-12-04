#!/usr/bin/env python3
"""
Seed script — populates Hindsight memory banks with realistic multi-visit
histories matching app/services/memory.py demo patients. Run once before demo.

Usage:
    python scripts/seed_demo.py

Requires HINDSIGHT_API_KEY and HINDSIGHT_BASE_URL in .env (or DEMO_MODE=true
for a dry run).
"""
import asyncio
import os
import sys

# Ensure project root is on path
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from dotenv import load_dotenv

load_dotenv()

from app.config import settings  # noqa: E402
from app.db import init_db  # noqa: E402
from app.services.memory import _seed_one_patient  # noqa: E402

# ─── Patient 1: Rajesh Kumar ────────────────────────────────────────────────
# 54 M, Type 2 Diabetes + Penicillin allergy
RAJESH = (
    "patient_001",
    "Patient Rajesh Kumar",
    [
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

# ─── Patient 2: Meera Iyer ──────────────────────────────────────────────────
# 29 F, Stage 1 Hypertension on Lisinopril 5mg
MEERA = (
    "patient_002",
    "Patient Meera Iyer",
    [
        (
            "visit_2026_09_20",
            "Patient Meera Iyer, age 29. Visited 2026-09-20. BP 148/94. "
            "Diagnosed Stage 1 Hypertension. "
            "Prescribed Lisinopril 5mg once daily. "
            "No known drug allergies.",
        ),
    ],
)

# ─── Patient 3: New Patient Demo ────────────────────────────────────────────
# Intentionally empty history for new-patient onboarding demo
NEW_PATIENT = (
    "patient_003",
    "Patient Demo New",
    [],
)


async def main() -> None:
    print("🏥 Initializing database...")
    init_db()

    if not settings.hindsight_configured:
        print("⚠️  Hindsight not configured (DEMO_MODE). Seeding will be a no-op.")
        print("   Set HINDSIGHT_API_KEY in .env to seed real memory banks.\n")

    patients = [RAJESH, MEERA, NEW_PATIENT]
    for bank_id, name, items in patients:
        print(f"📋 Seeding {name} ({bank_id}) — {len(items)} visits...")
        await _seed_one_patient(bank_id, name, items)
        print("   ✅ Done.\n")

    print("🎉 All 3 patients seeded successfully!")
    print("   Run the app:  python -m uvicorn main:app --port 8000 --reload")
    print("   Open:         http://localhost:8000")


if __name__ == "__main__":
    asyncio.run(main())
