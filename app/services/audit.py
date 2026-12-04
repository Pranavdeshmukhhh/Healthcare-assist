"""
Tamper-evident hash-chained audit log service — per-organization SHA-256 chain.

Every clinically significant action writes a row to `audit_log` scoped by
`organization_id` and linked to that organization's previous entry via
`prev_hash` and `event_hash = SHA256(prev_hash + canonical_payload)`.
"""
from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.infrastructure.database import get_engine
from app.infrastructure.models import AuditLogModel, OrganizationModel
from app.infrastructure.rls import apply_rls_context, reset_rls_context

log = logging.getLogger("clinic.audit")

GENESIS_HASH = "0" * 64


def compute_audit_hash(
    *,
    prev_hash: str,
    timestamp: str,
    actor: str,
    role: str,
    action: str,
    entity: str | None,
    entity_id: str | None,
    details_json: str | None,
) -> str:
    """Compute canonical SHA-256 digest linking an audit row to `prev_hash`."""
    canonical = json.dumps(
        {
            "timestamp": timestamp,
            "actor": actor,
            "role": role,
            "action": action,
            "entity": entity,
            "entity_id": entity_id,
            "details_json": details_json,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(f"{prev_hash}|{canonical}".encode()).hexdigest()


def verify_audit_chain(
    db_url: str | None = None,
    *,
    organization_id: str | None = None,
) -> tuple[bool, int, str]:
    """
    Walk `audit_log` ordered by `id ASC` and verify every organization's hash chain
    independently from `GENESIS_HASH` under strict RLS scoping.
    Returns `(ok, row_count, message)`.
    """
    engine = get_engine(db_url)
    with Session(bind=engine) as session:
        if organization_id is not None:
            org_ids = [organization_id]
        else:
            org_ids = list(
                session.scalars(
                    select(OrganizationModel.id).order_by(OrganizationModel.id.asc())
                ).all()
            )

    total_rows = 0
    for oid in org_ids:
        with Session(bind=engine) as session:
            apply_rls_context(session, organization_id=oid)
            try:
                rows = session.scalars(
                    select(AuditLogModel)
                    .where(AuditLogModel.organization_id == oid)
                    .order_by(AuditLogModel.id.asc())
                ).all()
            finally:
                reset_rls_context(session)

        expected_prev = GENESIS_HASH
        for row in rows:
            total_rows += 1
            if row.prev_hash != expected_prev:
                return (
                    False,
                    total_rows,
                    (
                        f"Audit chain broken at id={row.id} (org={oid}): "
                        f"expected prev_hash={expected_prev}, got {row.prev_hash}"
                    ),
                )
            expected_hash = compute_audit_hash(
                prev_hash=row.prev_hash,
                timestamp=row.timestamp,
                actor=row.actor,
                role=row.role,
                action=row.action,
                entity=row.entity,
                entity_id=row.entity_id,
                details_json=row.details_json,
            )
            if row.event_hash != expected_hash:
                return (
                    False,
                    total_rows,
                    (
                        f"Audit row tampered at id={row.id} (org={oid}): "
                        f"expected event_hash={expected_hash}, got {row.event_hash}"
                    ),
                )
            expected_prev = row.event_hash

    return True, total_rows, f"OK: verified {total_rows} audit log entries"


def append_audit(
    actor: str,
    role: str,
    action: str,
    entity: str | None = None,
    entity_id: str | None = None,
    details: dict[str, Any] | None = None,
    organization_id: str | None = None,
) -> None:
    """Write one hash-chained row to `audit_log`; log explicit ERROR with stack trace on failure."""
    from app.infrastructure.unit_of_work import UnitOfWork

    try:
        with UnitOfWork(immediate_write=True, organization_id=organization_id) as uow:
            uow.add_audit(
                actor=actor,
                role=role,
                action=action,
                entity=entity,
                entity_id=entity_id,
                details=details,
            )
            uow.commit()
        log.info(
            "AUDIT │ %-25s │ actor=%-15s │ role=%-12s │ %s:%s",
            action, actor, role, entity or "", entity_id or "",
        )
    except Exception:
        log.error(
            "❌ Audit write failed │ action=%s │ entity=%s:%s",
            action,
            entity or "",
            entity_id or "",
            exc_info=True,
        )
