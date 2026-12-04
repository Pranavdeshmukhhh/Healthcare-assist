"""Tenant-scoped inventory repository with row locking (`FOR UPDATE`), ledger, and idempotency."""
from __future__ import annotations

import datetime
import hashlib
import json
from typing import Any, cast

from sqlalchemy import CursorResult, func, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.domain.prescription import InsufficientStockError
from app.infrastructure.database import is_postgres
from app.infrastructure.models import (
    IdempotencyKeyModel,
    InventoryModel,
    InventoryMovementModel,
)
from app.services.tenant_context import DEFAULT_ORG_ID


def compute_request_hash(operation: str, prescription_id: str, payload: dict[str, Any]) -> str:
    """Compute canonical SHA-256 fingerprint binding an idempotency key to its exact request."""
    canonical = json.dumps(
        {
            "operation": operation,
            "prescription_id": prescription_id,
            "payload": payload,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _idem_to_dict(row: IdempotencyKeyModel) -> dict[str, Any]:
    return {
        "organization_id": row.organization_id,
        "key": row.key,
        "operation": row.operation,
        "prescription_id": row.prescription_id,
        "request_hash": row.request_hash,
        "status": row.status,
        "response_json": row.response_json,
        "created_at": row.created_at,
    }


def _movement_to_dict(row: InventoryMovementModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "medicine_name": row.medicine_name,
        "prescription_id": row.prescription_id,
        "quantity_delta": row.quantity_delta,
        "reason": row.reason,
        "idempotency_key": row.idempotency_key,
        "actor": row.actor,
        "created_at": row.created_at,
    }


class InventoryRepository:
    def __init__(self, session: Session, *, organization_id: str = DEFAULT_ORG_ID) -> None:
        self._session = session
        self._org_id = organization_id

    def list_all(self) -> list[dict[str, Any]]:
        rows = self._session.scalars(
            select(InventoryModel)
            .where(InventoryModel.organization_id == self._org_id)
            .order_by(InventoryModel.medicine_name.asc())
        ).all()
        return [
            {
                "medicine_name": r.medicine_name,
                "quantity": r.quantity,
                "reorder_threshold": r.reorder_threshold,
            }
            for r in rows
        ]

    def get_in_stock_names(self) -> list[str]:
        rows = self._session.scalars(
            select(InventoryModel.medicine_name).where(
                InventoryModel.organization_id == self._org_id,
                InventoryModel.quantity > 0,
            )
        ).all()
        return [str(r) for r in rows]

    def get_item(self, medicine_name: str) -> dict[str, Any] | None:
        row = self._session.get(InventoryModel, (self._org_id, medicine_name))
        if row is None:
            return None
        return {
            "organization_id": row.organization_id,
            "medicine_name": row.medicine_name,
            "quantity": row.quantity,
            "reorder_threshold": row.reorder_threshold,
        }

    def seed_if_missing(self, items: list[tuple[str, int, int]]) -> None:
        """
        Insert tenant inventory items that do not already exist (`ON CONFLICT DO NOTHING`),
        recording their opening balance in `inventory_movements` idempotently.
        """
        now = datetime.datetime.now(datetime.UTC).isoformat()
        for name, qty, threshold in items:
            vals = {
                "organization_id": self._org_id,
                "medicine_name": name,
                "quantity": qty,
                "reorder_threshold": threshold,
            }
            if is_postgres(self._session):
                inv_stmt_pg = pg_insert(InventoryModel).values(**vals).on_conflict_do_nothing(
                    index_elements=[InventoryModel.organization_id, InventoryModel.medicine_name]
                )
                res = cast(CursorResult[Any], self._session.execute(inv_stmt_pg))
            else:
                inv_stmt_sq = sqlite_insert(InventoryModel).values(**vals).on_conflict_do_nothing(
                    index_elements=[InventoryModel.organization_id, InventoryModel.medicine_name]
                )
                res = cast(CursorResult[Any], self._session.execute(inv_stmt_sq))

            if res.rowcount == 1 and qty != 0:
                self._insert_movement_ignore(
                    medicine_name=name,
                    prescription_id=None,
                    quantity_delta=qty,
                    reason="initial_seed",
                    idempotency_key=f"seed:{name}",
                    actor="system",
                    created_at=now,
                )

    def _insert_movement_ignore(
        self,
        *,
        medicine_name: str,
        prescription_id: str | None,
        quantity_delta: int,
        reason: str,
        idempotency_key: str,
        actor: str,
        created_at: str,
    ) -> None:
        vals = {
            "organization_id": self._org_id,
            "medicine_name": medicine_name,
            "prescription_id": prescription_id,
            "quantity_delta": quantity_delta,
            "reason": reason,
            "idempotency_key": idempotency_key,
            "actor": actor,
            "created_at": created_at,
        }
        if is_postgres(self._session):
            stmt_pg = pg_insert(InventoryMovementModel).values(**vals).on_conflict_do_nothing(
                index_elements=[
                    InventoryMovementModel.organization_id,
                    InventoryMovementModel.idempotency_key,
                ]
            )
            self._session.execute(stmt_pg)
        else:
            stmt_sq = sqlite_insert(InventoryMovementModel).values(**vals).on_conflict_do_nothing(
                index_elements=[
                    InventoryMovementModel.organization_id,
                    InventoryMovementModel.idempotency_key,
                ]
            )
            self._session.execute(stmt_sq)

    def get_movement_by_idempotency_key(self, idempotency_key: str) -> dict[str, Any] | None:
        row = self._session.scalar(
            select(InventoryMovementModel).where(
                InventoryMovementModel.organization_id == self._org_id,
                InventoryMovementModel.idempotency_key == idempotency_key,
            )
        )
        return _movement_to_dict(row) if row is not None else None

    def reserve_idempotency_key(
        self,
        *,
        key: str,
        operation: str,
        prescription_id: str,
        request_hash: str,
    ) -> tuple[bool, dict[str, Any] | None]:
        """
        Transactionally reserve a tenant-scoped idempotency key (`status='in_progress'`).
        Catches `IntegrityError` cleanly on concurrent duplicate arrivals.
        """
        existing = self._session.get(IdempotencyKeyModel, (self._org_id, key))
        if existing is not None:
            return False, _idem_to_dict(existing)

        now = datetime.datetime.now(datetime.UTC).isoformat()
        try:
            with self._session.begin_nested():
                self._session.add(
                    IdempotencyKeyModel(
                        organization_id=self._org_id,
                        key=key,
                        operation=operation,
                        prescription_id=prescription_id,
                        request_hash=request_hash,
                        status="in_progress",
                        response_json=None,
                        created_at=now,
                    )
                )
                self._session.flush()
            return True, None
        except IntegrityError:
            self._session.expire_all()
            winner = self._session.get(IdempotencyKeyModel, (self._org_id, key))
            return False, (_idem_to_dict(winner) if winner is not None else None)

    def complete_idempotency_key(
        self,
        *,
        key: str,
        response_payload: dict[str, Any],
    ) -> None:
        """Persist the canonical response payload onto a reserved tenant idempotency key."""
        row = self._session.get(IdempotencyKeyModel, (self._org_id, key))
        if row is not None:
            row.status = "completed"
            row.response_json = json.dumps(response_payload)
            self._session.flush()

    def lock_and_decrement(
        self,
        *,
        medicine_name: str,
        prescription_id: str,
        idempotency_key: str,
        actor: str,
    ) -> tuple[int, int]:
        """
        Lock tenant inventory row (`SELECT ... FOR UPDATE` on PostgreSQL, `BEGIN IMMEDIATE` on SQLite),
        decrement quantity by 1 if > 0, and append a -1 ledger entry to `inventory_movements`.
        """
        stmt = select(InventoryModel).where(
            InventoryModel.organization_id == self._org_id,
            InventoryModel.medicine_name == medicine_name,
        )
        if is_postgres(self._session):
            stmt = stmt.with_for_update()

        row = self._session.scalar(stmt)
        if row is None or row.quantity <= 0:
            raise InsufficientStockError(medicine_name)

        row.quantity -= 1
        now = datetime.datetime.now(datetime.UTC).isoformat()
        self._session.add(
            InventoryMovementModel(
                organization_id=self._org_id,
                medicine_name=medicine_name,
                prescription_id=prescription_id,
                quantity_delta=-1,
                reason="dispense",
                idempotency_key=idempotency_key,
                actor=actor,
                created_at=now,
            )
        )
        self._session.flush()
        return int(row.quantity), int(row.reorder_threshold)

    def sum_movements(self, medicine_name: str) -> int:
        total = self._session.scalar(
            select(func.coalesce(func.sum(InventoryMovementModel.quantity_delta), 0)).where(
                InventoryMovementModel.organization_id == self._org_id,
                InventoryMovementModel.medicine_name == medicine_name,
            )
        )
        return int(total or 0)
