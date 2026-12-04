"""Tenant-scoped Transactional Outbox repository with SKIP LOCKED, leases, fencing & traces."""
from __future__ import annotations

import datetime
import json
import uuid
from typing import Any, cast

from sqlalchemy import CursorResult, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.orm import Session

from app.infrastructure.database import is_postgres
from app.infrastructure.models import NotificationDedupModel, OutboxEventModel
from app.services.tenant_context import DEFAULT_ORG_ID
from app.services.tracing import get_trace_id, get_traceparent


def _event_to_dict(row: OutboxEventModel) -> dict[str, Any]:
    return {
        "id": row.id,
        "organization_id": row.organization_id,
        "event_type": row.event_type,
        "aggregate_id": row.aggregate_id,
        "idempotency_key": row.idempotency_key,
        "payload": json.loads(row.payload_json),
        "status": row.status,
        "attempt_count": row.attempt_count,
        "next_retry_at": row.next_retry_at,
        "lease_owner": row.lease_owner,
        "lease_expires_at": row.lease_expires_at,
        "fence_token": row.fence_token,
        "trace_id": row.trace_id,
        "traceparent": row.traceparent,
        "last_error": row.last_error,
        "created_at": row.created_at,
        "processed_at": row.processed_at,
    }


class OutboxRepository:
    def __init__(self, session: Session, *, organization_id: str = DEFAULT_ORG_ID) -> None:
        self._session = session
        self._org_id = organization_id

    def enqueue(
        self,
        *,
        event_type: str,
        aggregate_id: str,
        idempotency_key: str,
        payload: dict[str, Any],
        trace_id: str | None = None,
        traceparent: str | None = None,
    ) -> str:
        """Insert a tenant-scoped pending outbox event with active trace context."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        event_id = str(uuid.uuid4())
        vals = {
            "id": event_id,
            "organization_id": self._org_id,
            "event_type": event_type,
            "aggregate_id": aggregate_id,
            "idempotency_key": idempotency_key,
            "payload_json": json.dumps(payload),
            "status": "pending",
            "attempt_count": 0,
            "next_retry_at": now,
            "lease_owner": None,
            "lease_expires_at": None,
            "fence_token": 0,
            "trace_id": trace_id or get_trace_id(),
            "traceparent": traceparent or get_traceparent(),
            "last_error": None,
            "created_at": now,
            "processed_at": None,
        }
        if is_postgres(self._session):
            stmt_pg = pg_insert(OutboxEventModel).values(**vals).on_conflict_do_nothing(
                index_elements=[
                    OutboxEventModel.organization_id,
                    OutboxEventModel.idempotency_key,
                ]
            )
            self._session.execute(stmt_pg)
        else:
            stmt_sq = sqlite_insert(OutboxEventModel).values(**vals).on_conflict_do_nothing(
                index_elements=[
                    OutboxEventModel.organization_id,
                    OutboxEventModel.idempotency_key,
                ]
            )
            self._session.execute(stmt_sq)
        return event_id

    def claim_pending(
        self,
        limit: int = 5,
        *,
        lease_owner: str = "default-worker",
        lease_duration_s: float = 60.0,
        all_orgs: bool = False,
    ) -> list[dict[str, Any]]:
        """
        Claim due pending events (`SELECT ... FOR UPDATE SKIP LOCKED` on PostgreSQL).
        When `all_orgs=False`, restricts to `self._org_id`.
        """
        now_dt = datetime.datetime.now(datetime.UTC)
        now = now_dt.isoformat()
        expires = (now_dt + datetime.timedelta(seconds=lease_duration_s)).isoformat()
        stmt = select(OutboxEventModel).where(
            OutboxEventModel.status == "pending",
            OutboxEventModel.next_retry_at <= now,
        )
        if not all_orgs:
            stmt = stmt.where(OutboxEventModel.organization_id == self._org_id)
        stmt = stmt.order_by(OutboxEventModel.created_at.asc()).limit(limit)
        if is_postgres(self._session):
            stmt = stmt.with_for_update(skip_locked=True)

        rows = self._session.scalars(stmt).all()
        claimed: list[dict[str, Any]] = []
        for row in rows:
            row.status = "processing"
            row.lease_owner = lease_owner
            row.lease_expires_at = expires
            row.fence_token = int(row.fence_token or 0) + 1
            row.next_retry_at = now
            claimed.append(_event_to_dict(row))
        self._session.flush()
        return claimed

    def reclaim_stale_processing(
        self,
        stale_after_seconds: float = 60.0,
        *,
        all_orgs: bool = False,
    ) -> int:
        """Reset expired `processing` leases back to `pending` while preserving `fence_token`."""
        now_dt = datetime.datetime.now(datetime.UTC)
        now_iso = now_dt.isoformat()
        cutoff = (now_dt - datetime.timedelta(seconds=stale_after_seconds)).isoformat()
        stmt = update(OutboxEventModel).where(
            OutboxEventModel.status == "processing",
            or_(
                OutboxEventModel.lease_expires_at <= now_iso,
                OutboxEventModel.lease_expires_at.is_(None)
                & (OutboxEventModel.next_retry_at <= cutoff),
            ),
        )
        if not all_orgs:
            stmt = stmt.where(OutboxEventModel.organization_id == self._org_id)
        stmt = stmt.values(
            status="pending",
            lease_owner=None,
            lease_expires_at=None,
            next_retry_at=now_iso,
        )
        res = cast(CursorResult[Any], self._session.execute(stmt))
        return int(res.rowcount or 0)

    def renew_lease(
        self,
        event_id: str,
        *,
        lease_owner: str,
        fence_token: int,
        lease_seconds: float,
    ) -> bool:
        """Extend `lease_expires_at` only if owned by `(organization_id, lease_owner, fence_token)`."""
        new_expires = (
            datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(seconds=lease_seconds)
        ).isoformat()
        stmt = (
            update(OutboxEventModel)
            .where(
                OutboxEventModel.id == event_id,
                OutboxEventModel.organization_id == self._org_id,
                OutboxEventModel.status == "processing",
                OutboxEventModel.lease_owner == lease_owner,
                OutboxEventModel.fence_token == fence_token,
            )
            .values(lease_expires_at=new_expires)
        )
        res = cast(CursorResult[Any], self._session.execute(stmt))
        return res.rowcount == 1

    def mark_processed(
        self,
        event_id: str,
        *,
        lease_owner: str,
        fence_token: int,
        delivery_outcome: str | None = None,
    ) -> bool:
        """Fenced state transition `processing -> processed` within `self._org_id`."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        values: dict[str, Any] = {
            "status": "processed",
            "processed_at": now,
            "last_error": None,
            "lease_owner": None,
            "lease_expires_at": None,
        }
        if delivery_outcome is not None:
            row = self._session.scalar(
                select(OutboxEventModel).where(
                    OutboxEventModel.id == event_id,
                    OutboxEventModel.organization_id == self._org_id,
                )
            )
            if row is not None:
                payload = json.loads(row.payload_json)
                payload["delivery_outcome"] = delivery_outcome
                values["payload_json"] = json.dumps(payload)
        stmt = (
            update(OutboxEventModel)
            .where(
                OutboxEventModel.id == event_id,
                OutboxEventModel.organization_id == self._org_id,
                OutboxEventModel.status == "processing",
                OutboxEventModel.lease_owner == lease_owner,
                OutboxEventModel.fence_token == fence_token,
            )
            .values(**values)
        )
        res = cast(CursorResult[Any], self._session.execute(stmt))
        return res.rowcount == 1

    def mark_retry_or_dead_letter(
        self,
        *,
        event_id: str,
        lease_owner: str,
        fence_token: int,
        attempt_count: int,
        max_retries: int,
        backoff_seconds: float,
        error: str,
        force_dead_letter: bool = False,
    ) -> str | None:
        """Fenced failure update scoped to `self._org_id`."""
        next_attempts = attempt_count + 1
        new_status = "dead_letter" if (force_dead_letter or next_attempts >= max_retries) else "pending"
        next_retry = (
            datetime.datetime.now(datetime.UTC)
            + datetime.timedelta(seconds=backoff_seconds)
        ).isoformat()
        stmt = (
            update(OutboxEventModel)
            .where(
                OutboxEventModel.id == event_id,
                OutboxEventModel.organization_id == self._org_id,
                OutboxEventModel.status == "processing",
                OutboxEventModel.lease_owner == lease_owner,
                OutboxEventModel.fence_token == fence_token,
            )
            .values(
                status=new_status,
                attempt_count=next_attempts,
                next_retry_at=next_retry,
                lease_owner=None,
                lease_expires_at=None,
                last_error=error[:500],
            )
        )
        res = cast(CursorResult[Any], self._session.execute(stmt))
        return new_status if res.rowcount == 1 else None

    mark_failed = mark_retry_or_dead_letter

    def mark_skipped_disabled(
        self,
        event_id: str,
        *,
        lease_owner: str,
        fence_token: int,
    ) -> bool:
        """
        Fenced transition `processing -> skipped_disabled` so unconfigured-provider events
        remain distinct from `processed` and can be replayed via `replay_skipped_disabled()`.
        """
        values: dict[str, Any] = {
            "status": "skipped_disabled",
            "processed_at": None,
            "last_error": None,
            "lease_owner": None,
            "lease_expires_at": None,
        }
        row = self._session.scalar(
            select(OutboxEventModel).where(
                OutboxEventModel.id == event_id,
                OutboxEventModel.organization_id == self._org_id,
            )
        )
        if row is not None:
            payload = json.loads(row.payload_json)
            payload["delivery_outcome"] = "skipped_disabled"
            values["payload_json"] = json.dumps(payload)
        stmt = (
            update(OutboxEventModel)
            .where(
                OutboxEventModel.id == event_id,
                OutboxEventModel.organization_id == self._org_id,
                OutboxEventModel.status == "processing",
                OutboxEventModel.lease_owner == lease_owner,
                OutboxEventModel.fence_token == fence_token,
            )
            .values(**values)
        )
        res = cast(CursorResult[Any], self._session.execute(stmt))
        return res.rowcount == 1

    def replay_skipped_disabled(self) -> int:
        """Transition all `skipped_disabled` events for `self._org_id` back to `pending`."""
        now = datetime.datetime.now(datetime.UTC).isoformat()
        stmt = (
            update(OutboxEventModel)
            .where(
                OutboxEventModel.organization_id == self._org_id,
                OutboxEventModel.status == "skipped_disabled",
            )
            .values(
                status="pending",
                next_retry_at=now,
                lease_owner=None,
                lease_expires_at=None,
                last_error=None,
            )
        )
        res = cast(CursorResult[Any], self._session.execute(stmt))
        return int(res.rowcount or 0)

    def has_notification_dedup(self, dedup_key: str) -> bool:
        """True if `dedup_key` has already been recorded for `self._org_id`."""
        hit = self._session.scalar(
            select(NotificationDedupModel.id)
            .where(
                NotificationDedupModel.organization_id == self._org_id,
                NotificationDedupModel.dedup_key == dedup_key,
            )
            .limit(1)
        )
        return hit is not None

    def record_notification_dedup(self, dedup_key: str) -> bool:
        """
        Atomically record `(organization_id, dedup_key)` in `notification_dedup`
        (`ON CONFLICT DO NOTHING`). Returns True only when a new dedup row was inserted.
        """
        now = datetime.datetime.now(datetime.UTC).isoformat()
        vals = {
            "organization_id": self._org_id,
            "dedup_key": dedup_key,
            "created_at": now,
        }
        if is_postgres(self._session):
            stmt_pg = (
                pg_insert(NotificationDedupModel)
                .values(**vals)
                .on_conflict_do_nothing(
                    index_elements=[
                        NotificationDedupModel.organization_id,
                        NotificationDedupModel.dedup_key,
                    ]
                )
            )
            res = cast(CursorResult[Any], self._session.execute(stmt_pg))
        else:
            stmt_sq = (
                sqlite_insert(NotificationDedupModel)
                .values(**vals)
                .on_conflict_do_nothing(
                    index_elements=[
                        NotificationDedupModel.organization_id,
                        NotificationDedupModel.dedup_key,
                    ]
                )
            )
            res = cast(CursorResult[Any], self._session.execute(stmt_sq))
        return int(res.rowcount or 0) == 1

    def count_pending(self, *, all_orgs: bool = False) -> int:
        stmt = select(func.count()).select_from(OutboxEventModel).where(
            OutboxEventModel.status == "pending"
        )
        if not all_orgs:
            stmt = stmt.where(OutboxEventModel.organization_id == self._org_id)
        return int(self._session.scalar(stmt) or 0)

    def list_by_aggregate(self, aggregate_id: str) -> list[dict[str, Any]]:
        rows = self._session.scalars(
            select(OutboxEventModel)
            .where(
                OutboxEventModel.organization_id == self._org_id,
                OutboxEventModel.aggregate_id == aggregate_id,
            )
            .order_by(OutboxEventModel.created_at.asc())
        ).all()
        return [_event_to_dict(r) for r in rows]
