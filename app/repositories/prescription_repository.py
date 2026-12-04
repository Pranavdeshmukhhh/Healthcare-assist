"""Tenant-scoped prescription repository with multi-item persistence & optimistic locking."""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any, cast

from sqlalchemy import CursorResult, delete, select, update
from sqlalchemy.orm import Session

from app.domain.prescription import (
    OptimisticLockError,
    PrescriptionStatus,
    validate_transition,
)
from app.infrastructure.models import PrescriptionItemModel, PrescriptionModel
from app.services.tenant_context import DEFAULT_ORG_ID


def _item_to_dict(item: PrescriptionItemModel) -> dict[str, Any]:
    return {
        "item_id": item.item_id,
        "organization_id": item.organization_id,
        "prescription_id": item.prescription_id,
        "medicine_name": item.medicine_name,
        "dosage": item.dosage,
        "item_status": item.item_status,
    }


def _to_dict(
    row: PrescriptionModel,
    items: list[PrescriptionItemModel] | None = None,
) -> dict[str, Any]:
    item_dicts = [_item_to_dict(i) for i in (items or [])]
    if not item_dicts:
        item_dicts = [
            {
                "item_id": f"{row.prescription_id}_item_00",
                "organization_id": row.organization_id,
                "prescription_id": row.prescription_id,
                "medicine_name": row.medicine_name,
                "dosage": row.dosage,
                "item_status": row.status,
            }
        ]
    return {
        "prescription_id": row.prescription_id,
        "organization_id": row.organization_id,
        "patient_id": row.patient_id,
        "medicine_name": row.medicine_name,
        "dosage": row.dosage,
        "notes": row.notes,
        "status": row.status,
        "version": row.version,
        "created_at": row.created_at,
        "allergies_json": row.allergies_json,
        "current_meds_json": row.current_meds_json,
        "items": item_dicts,
    }


class PrescriptionRepository:
    def __init__(self, session: Session, *, organization_id: str = DEFAULT_ORG_ID) -> None:
        self._session = session
        self._org_id = organization_id

    def list_items(self, prescription_id: str) -> list[dict[str, Any]]:
        rows = self._session.scalars(
            select(PrescriptionItemModel)
            .where(
                PrescriptionItemModel.organization_id == self._org_id,
                PrescriptionItemModel.prescription_id == prescription_id,
            )
            .order_by(PrescriptionItemModel.item_id.asc())
        ).all()
        return [_item_to_dict(r) for r in rows]

    def get_by_id(self, prescription_id: str) -> dict[str, Any] | None:
        row = self._session.scalar(
            select(PrescriptionModel).where(
                PrescriptionModel.organization_id == self._org_id,
                PrescriptionModel.prescription_id == prescription_id,
            )
        )
        if row is None:
            return None
        items = self._session.scalars(
            select(PrescriptionItemModel)
            .where(
                PrescriptionItemModel.organization_id == self._org_id,
                PrescriptionItemModel.prescription_id == prescription_id,
            )
            .order_by(PrescriptionItemModel.item_id.asc())
        ).all()
        return _to_dict(row, list(items))

    def create(
        self,
        *,
        prescription_id: str,
        patient_id: str,
        medicine_name: str,
        dosage: str,
        notes: str,
        created_at: str,
        allergies: list[str],
        current_meds: list[str],
        status: PrescriptionStatus = PrescriptionStatus.DRAFT,
        items: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        item_specs = [
            {
                "medicine_name": str(it.get("medicine_name") or "").strip() or "Unknown",
                "dosage": str(it.get("dosage") or "").strip() or "As directed",
            }
            for it in (items or [])
            if str(it.get("medicine_name") or "").strip()
        ]
        if not item_specs:
            item_specs = [{"medicine_name": medicine_name, "dosage": dosage}]

        top_med = item_specs[0]["medicine_name"]
        top_dose = item_specs[0]["dosage"]

        model = PrescriptionModel(
            prescription_id=prescription_id,
            organization_id=self._org_id,
            patient_id=patient_id,
            medicine_name=top_med,
            dosage=top_dose,
            notes=notes,
            status=status.value,
            version=1,
            created_at=created_at,
            allergies_json=json.dumps(allergies),
            current_meds_json=json.dumps(current_meds),
        )
        self._session.add(model)
        self._session.flush()

        item_models: list[PrescriptionItemModel] = []
        for idx, spec in enumerate(item_specs):
            im = PrescriptionItemModel(
                item_id=f"{prescription_id}_item_{idx:02d}",
                organization_id=self._org_id,
                prescription_id=prescription_id,
                medicine_name=spec["medicine_name"],
                dosage=spec["dosage"],
                item_status=status.value,
            )
            self._session.add(im)
            item_models.append(im)

        self._session.flush()
        return _to_dict(model, item_models)

    def list_by_status(self, status: PrescriptionStatus | str) -> list[dict[str, Any]]:
        target = status.value if isinstance(status, PrescriptionStatus) else str(status)
        rows = self._session.scalars(
            select(PrescriptionModel)
            .where(
                PrescriptionModel.organization_id == self._org_id,
                PrescriptionModel.status == target,
            )
            .order_by(PrescriptionModel.created_at.desc())
        ).all()
        if not rows:
            return []

        rx_ids = [r.prescription_id for r in rows]
        all_items = self._session.scalars(
            select(PrescriptionItemModel)
            .where(
                PrescriptionItemModel.organization_id == self._org_id,
                PrescriptionItemModel.prescription_id.in_(rx_ids),
            )
            .order_by(PrescriptionItemModel.item_id.asc())
        ).all()
        by_rx: dict[str, list[PrescriptionItemModel]] = defaultdict(list)
        for im in all_items:
            by_rx[im.prescription_id].append(im)
        return [_to_dict(r, by_rx.get(r.prescription_id)) for r in rows]

    def transition_status(
        self,
        *,
        prescription_id: str,
        expected_status: PrescriptionStatus | str,
        target_status: PrescriptionStatus | str,
        expected_version: int,
        medicine_name: str | None = None,
        dosage: str | None = None,
        allergies: list[str] | None = None,
        current_meds: list[str] | None = None,
        items_override: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        """
        Validate state transition in the domain state machine, then execute an
        optimistically-locked tenant-scoped conditional UPDATE incrementing `version`.
        """
        exp_str = (
            expected_status.value
            if isinstance(expected_status, PrescriptionStatus)
            else str(expected_status)
        )
        tgt_str = (
            target_status.value
            if isinstance(target_status, PrescriptionStatus)
            else str(target_status)
        )
        validate_transition(exp_str, tgt_str)

        clean_override = [
            {
                "medicine_name": str(it.get("medicine_name") or "").strip(),
                "dosage": str(it.get("dosage") or "").strip() or "As directed",
            }
            for it in (items_override or [])
            if str(it.get("medicine_name") or "").strip()
        ]

        values: dict[str, Any] = {
            "status": tgt_str,
            "version": expected_version + 1,
        }
        if clean_override:
            values["medicine_name"] = clean_override[0]["medicine_name"]
            values["dosage"] = clean_override[0]["dosage"]
        else:
            if medicine_name is not None:
                values["medicine_name"] = medicine_name
            if dosage is not None:
                values["dosage"] = dosage
        if allergies is not None:
            values["allergies_json"] = json.dumps(allergies)
        if current_meds is not None:
            values["current_meds_json"] = json.dumps(current_meds)

        stmt = (
            update(PrescriptionModel)
            .where(
                PrescriptionModel.organization_id == self._org_id,
                PrescriptionModel.prescription_id == prescription_id,
                PrescriptionModel.status == exp_str,
                PrescriptionModel.version == expected_version,
            )
            .values(**values)
        )
        res = cast(CursorResult[Any], self._session.execute(stmt))
        if res.rowcount != 1:
            raise OptimisticLockError(prescription_id, exp_str, expected_version)

        if clean_override:
            self._session.execute(
                delete(PrescriptionItemModel).where(
                    PrescriptionItemModel.organization_id == self._org_id,
                    PrescriptionItemModel.prescription_id == prescription_id,
                )
            )
            for idx, spec in enumerate(clean_override):
                self._session.add(
                    PrescriptionItemModel(
                        item_id=f"{prescription_id}_item_{idx:02d}",
                        organization_id=self._org_id,
                        prescription_id=prescription_id,
                        medicine_name=spec["medicine_name"],
                        dosage=spec["dosage"],
                        item_status=tgt_str,
                    )
                )
        else:
            self._session.execute(
                update(PrescriptionItemModel)
                .where(
                    PrescriptionItemModel.organization_id == self._org_id,
                    PrescriptionItemModel.prescription_id == prescription_id,
                )
                .values(item_status=tgt_str)
            )
            if medicine_name is not None or dosage is not None:
                first_item = self._session.scalar(
                    select(PrescriptionItemModel)
                    .where(
                        PrescriptionItemModel.organization_id == self._org_id,
                        PrescriptionItemModel.prescription_id == prescription_id,
                    )
                    .order_by(PrescriptionItemModel.item_id.asc())
                    .limit(1)
                )
                if first_item is not None:
                    if medicine_name is not None:
                        first_item.medicine_name = medicine_name
                    if dosage is not None:
                        first_item.dosage = dosage
                else:
                    parent = self._session.scalar(
                        select(PrescriptionModel).where(
                            PrescriptionModel.organization_id == self._org_id,
                            PrescriptionModel.prescription_id == prescription_id,
                        )
                    )
                    if parent is not None:
                        self._session.add(
                            PrescriptionItemModel(
                                item_id=f"{prescription_id}_item_00",
                                organization_id=self._org_id,
                                prescription_id=prescription_id,
                                medicine_name=parent.medicine_name,
                                dosage=parent.dosage,
                                item_status=tgt_str,
                            )
                        )

        self._session.flush()
        self._session.expire_all()
        updated = self.get_by_id(prescription_id)
        assert updated is not None
        return updated
