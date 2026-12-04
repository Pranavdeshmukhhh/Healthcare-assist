"""Patient clinical profile repository with concurrency-safe locked upserts & tenant isolation."""
from __future__ import annotations

import datetime
import json
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.infrastructure.database import is_postgres
from app.infrastructure.models import PatientProfileModel, PrescriptionModel, SeededPatientModel
from app.services.tenant_context import DEFAULT_ORG_ID


def merge_unique(existing: list[str], incoming: list[str]) -> list[str]:
    """Strip whitespace and merge string lists, deduplicating case-insensitively."""
    seen: set[str] = set()
    merged: list[str] = []
    for item in [*existing, *incoming]:
        cleaned = item.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            merged.append(cleaned)
    return merged


def parse_json_list(raw: str | None) -> list[str]:
    """Safely parse a JSON-encoded list of strings, returning [] on error."""
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x).strip() for x in parsed if str(x).strip()]
    except (json.JSONDecodeError, TypeError):
        pass
    return []


class PatientRepository:
    def __init__(self, session: Session, *, organization_id: str = DEFAULT_ORG_ID) -> None:
        self._session = session
        self._org_id = organization_id

    def get_profile(self, patient_id: str) -> tuple[list[str], list[str]]:
        row = self._session.get(PatientProfileModel, (self._org_id, patient_id))
        if row is None:
            return [], []
        return (
            parse_json_list(row.allergies_json),
            parse_json_list(row.current_meds_json),
        )

    def upsert_profile(
        self,
        patient_id: str,
        allergies: list[str],
        current_meds: list[str],
    ) -> tuple[list[str], list[str]]:
        """
        Concurrency-safe profile merge-upsert:
          1. Insert empty row if missing (`ON CONFLICT DO NOTHING`) so row exists cleanly.
          2. Lock row (`SELECT ... FOR UPDATE` on PostgreSQL; serialized via `BEGIN IMMEDIATE` on SQLite).
          3. Merge allergies & meds and `UPDATE` inside the same transaction -> zero lost updates.
        """
        now = datetime.datetime.now(datetime.UTC).isoformat()
        seed_vals = {
            "organization_id": self._org_id,
            "patient_id": patient_id,
            "allergies_json": "[]",
            "current_meds_json": "[]",
            "updated_at": now,
        }
        if is_postgres(self._session):
            stmt_pg = (
                pg_insert(PatientProfileModel)
                .values(**seed_vals)
                .on_conflict_do_nothing(
                    index_elements=[
                        PatientProfileModel.organization_id,
                        PatientProfileModel.patient_id,
                    ]
                )
            )
            self._session.execute(stmt_pg)
        else:
            stmt_sq = (
                sqlite_insert(PatientProfileModel)
                .values(**seed_vals)
                .on_conflict_do_nothing(
                    index_elements=[
                        PatientProfileModel.organization_id,
                        PatientProfileModel.patient_id,
                    ]
                )
            )
            self._session.execute(stmt_sq)

        lock_stmt = select(PatientProfileModel).where(
            PatientProfileModel.organization_id == self._org_id,
            PatientProfileModel.patient_id == patient_id,
        )
        if is_postgres(self._session):
            lock_stmt = lock_stmt.with_for_update()

        row = self._session.scalar(lock_stmt)
        assert row is not None
        existing_allergies = parse_json_list(row.allergies_json)
        existing_meds = parse_json_list(row.current_meds_json)
        merged_allergies = merge_unique(existing_allergies, allergies)
        merged_meds = merge_unique(existing_meds, current_meds)

        row.allergies_json = json.dumps(merged_allergies)
        row.current_meds_json = json.dumps(merged_meds)
        row.updated_at = now
        self._session.flush()
        return merged_allergies, merged_meds

    def patient_exists_in_org(self, patient_id: str) -> bool:
        """True if patient has a profile or prescription in the active organization."""
        if self._session.get(PatientProfileModel, (self._org_id, patient_id)) is not None:
            return True
        rx = self._session.scalar(
            select(PrescriptionModel.prescription_id)
            .where(
                PrescriptionModel.organization_id == self._org_id,
                PrescriptionModel.patient_id == patient_id,
            )
            .limit(1)
        )
        return rx is not None

    def list_recent_patients(self, limit: int = 50) -> list[dict[str, Any]]:
        """Return recent patients scoped to the active organization."""
        subq = (
            select(
                PrescriptionModel.patient_id.label("pid"),
                func.max(PrescriptionModel.created_at).label("max_created"),
                func.count(PrescriptionModel.prescription_id).label("visit_count"),
            )
            .where(PrescriptionModel.organization_id == self._org_id)
            .group_by(PrescriptionModel.patient_id)
            .subquery()
        )
        stmt = (
            select(
                PrescriptionModel.patient_id,
                PrescriptionModel.medicine_name.label("last_medicine"),
                PrescriptionModel.dosage.label("last_dosage"),
                PrescriptionModel.created_at.label("last_visit"),
                subq.c.visit_count,
            )
            .join(
                subq,
                (PrescriptionModel.patient_id == subq.c.pid)
                & (PrescriptionModel.created_at == subq.c.max_created),
            )
            .where(PrescriptionModel.organization_id == self._org_id)
            .order_by(PrescriptionModel.created_at.desc())
            .limit(limit)
        )
        rows = self._session.execute(stmt).mappings().all()
        seen: set[str] = set()
        result: list[dict[str, Any]] = []
        for r in rows:
            pid = str(r["patient_id"])
            if pid in seen:
                continue
            seen.add(pid)
            result.append(dict(r))
        return result

    def is_seed_key_done(self, seed_key: str) -> bool:
        return self._session.get(SeededPatientModel, seed_key) is not None

    def mark_seed_key_done(self, seed_key: str) -> None:
        now = datetime.datetime.now(datetime.UTC).isoformat()
        if is_postgres(self._session):
            stmt_pg = pg_insert(SeededPatientModel).values(
                patient_id=seed_key, seeded_at=now
            ).on_conflict_do_nothing(index_elements=[SeededPatientModel.patient_id])
            self._session.execute(stmt_pg)
        else:
            stmt_sq = sqlite_insert(SeededPatientModel).values(
                patient_id=seed_key, seeded_at=now
            ).on_conflict_do_nothing(index_elements=[SeededPatientModel.patient_id])
            self._session.execute(stmt_sq)
