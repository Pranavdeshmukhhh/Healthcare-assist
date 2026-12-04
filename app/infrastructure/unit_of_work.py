"""Unit of Work coordinating tenant-scoped repositories, PostgreSQL RLS, audit logging, and transactions."""
from __future__ import annotations

import datetime
import json
from types import TracebackType
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.infrastructure.database import get_engine, is_postgres
from app.infrastructure.models import AuditLogModel
from app.infrastructure.rls import apply_rls_context, reset_rls_context
from app.repositories.inventory_repository import InventoryRepository
from app.repositories.outbox_repository import OutboxRepository
from app.repositories.patient_repository import PatientRepository
from app.repositories.prescription_repository import PrescriptionRepository
from app.services.audit import GENESIS_HASH, compute_audit_hash
from app.services.tenant_context import get_current_org_id


class UnitOfWork:
    """
    Transactional boundary across Patient, Prescription, Inventory, Outbox, and AuditLog.

    Sets transaction-local PostgreSQL RLS context (`app.current_org_id`),
    binds `organization_id` into every repository, and uses `BEGIN IMMEDIATE` on SQLite
    when `immediate_write=True` so concurrent writers serialize without lost updates.
    """

    def __init__(
        self,
        *,
        immediate_write: bool = False,
        db_url: str | None = None,
        organization_id: str | None = None,
    ) -> None:
        self._immediate_write = immediate_write
        self._db_url = db_url
        self.organization_id = (organization_id or "").strip() or get_current_org_id()
        self._session: Session | None = None
        self._last_audit_hash: str | None = None

    @property
    def session(self) -> Session:
        assert self._session is not None, "UnitOfWork must be used inside a `with` block"
        return self._session

    def __enter__(self) -> UnitOfWork:
        engine = get_engine(self._db_url)
        self._session = Session(bind=engine, expire_on_commit=False)
        self._last_audit_hash = None
        if self._immediate_write and not is_postgres(self._session):
            self._session.execute(text("BEGIN IMMEDIATE"))
        apply_rls_context(
            self._session,
            organization_id=self.organization_id,
        )
        self.patients = PatientRepository(self._session, organization_id=self.organization_id)
        self.prescriptions = PrescriptionRepository(
            self._session, organization_id=self.organization_id
        )
        self.inventory = InventoryRepository(self._session, organization_id=self.organization_id)
        self.outbox = OutboxRepository(self._session, organization_id=self.organization_id)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc_val: BaseException | None,
        exc_tb: TracebackType | None,
    ) -> None:
        try:
            if exc_type is not None:
                self.rollback()
            elif self._session is not None:
                reset_rls_context(self._session)
        finally:
            if self._session is not None:
                self._session.close()
                self._session = None

    def add_audit(
        self,
        *,
        actor: str,
        role: str,
        action: str,
        entity: str | None = None,
        entity_id: str | None = None,
        details: dict[str, Any] | None = None,
        organization_id: str | None = None,
    ) -> None:
        """Append a per-organization hash-chained audit row inside the current transaction."""
        target_org = (organization_id or "").strip() or self.organization_id
        if self._last_audit_hash is None or target_org != self.organization_id:
            if is_postgres(self.session):
                self.session.execute(
                    text("SELECT pg_advisory_xact_lock(hashtext(:org_id))"),
                    {"org_id": target_org},
                )
            latest = self.session.scalar(
                select(AuditLogModel.event_hash)
                .where(AuditLogModel.organization_id == target_org)
                .order_by(AuditLogModel.id.desc())
                .limit(1)
            )
            prev_hash = str(latest) if latest else GENESIS_HASH
        else:
            prev_hash = self._last_audit_hash

        timestamp = datetime.datetime.now(datetime.UTC).isoformat()
        details_json = json.dumps(details, sort_keys=True) if details else None
        event_hash = compute_audit_hash(
            prev_hash=prev_hash,
            timestamp=timestamp,
            actor=actor,
            role=role,
            action=action,
            entity=entity,
            entity_id=entity_id,
            details_json=details_json,
        )
        self.session.add(
            AuditLogModel(
                organization_id=target_org,
                timestamp=timestamp,
                actor=actor,
                role=role,
                action=action,
                entity=entity,
                entity_id=entity_id,
                details_json=details_json,
                prev_hash=prev_hash,
                event_hash=event_hash,
            )
        )
        self.session.flush()
        if target_org == self.organization_id:
            self._last_audit_hash = event_hash

    def commit(self) -> None:
        self.session.commit()

    def rollback(self) -> None:
        if self._session is not None:
            self._session.rollback()
