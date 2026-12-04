"""Idempotency keys, multi-item prescriptions, outbox leases/fencing, and audit hash chain.

Revision ID: 0002_idempotency_and_hardening
Revises: 0001_initial_schema
Create Date: 2026-12-04
"""
from __future__ import annotations

import hashlib
import json
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002_idempotency_and_hardening"
down_revision: str | Sequence[str] | None = "0001_initial_schema"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_GENESIS_HASH = "0" * 64


def upgrade() -> None:
    op.create_table(
        "idempotency_keys",
        sa.Column("key", sa.String(length=160), primary_key=True),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("prescription_id", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="in_progress"),
        sa.Column("response_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(length=64), nullable=False),
    )
    op.create_index("ix_idem_prescription_id", "idempotency_keys", ["prescription_id"])

    op.create_table(
        "prescription_items",
        sa.Column("item_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "prescription_id",
            sa.String(length=64),
            sa.ForeignKey("prescriptions.prescription_id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("dosage", sa.String(length=255), nullable=False),
        sa.Column("item_status", sa.String(length=32), nullable=False, server_default="draft"),
    )
    op.create_index("ix_rx_items_prescription_id", "prescription_items", ["prescription_id"])

    with op.batch_alter_table("outbox_events") as batch_op:
        batch_op.add_column(sa.Column("lease_owner", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("lease_expires_at", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("fence_token", sa.Integer(), nullable=False, server_default="0")
        )
    op.create_index("ix_outbox_status_lease", "outbox_events", ["status", "lease_expires_at"])

    with op.batch_alter_table("audit_log") as batch_op:
        batch_op.add_column(
            sa.Column("prev_hash", sa.String(length=64), nullable=False, server_default=_GENESIS_HASH)
        )
        batch_op.add_column(
            sa.Column("event_hash", sa.String(length=64), nullable=False, server_default="")
        )

    # Backfill existing historical audit_log rows ordered by id ASC so existing DBs pass verify_audit.py.
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT id, timestamp, actor, role, action, entity, entity_id, details_json "
            "FROM audit_log ORDER BY id ASC"
        )
    ).mappings().all()
    prev_hash = _GENESIS_HASH
    for row in rows:
        canonical = json.dumps(
            {
                "timestamp": row["timestamp"],
                "actor": row["actor"],
                "role": row["role"],
                "action": row["action"],
                "entity": row["entity"],
                "entity_id": row["entity_id"],
                "details_json": row["details_json"],
            },
            sort_keys=True,
            separators=(",", ":"),
        )
        event_hash = hashlib.sha256(f"{prev_hash}|{canonical}".encode()).hexdigest()
        bind.execute(
            sa.text(
                "UPDATE audit_log SET prev_hash = :prev_hash, event_hash = :event_hash "
                "WHERE id = :id"
            ),
            {"prev_hash": prev_hash, "event_hash": event_hash, "id": row["id"]},
        )
        prev_hash = event_hash


def downgrade() -> None:
    with op.batch_alter_table("audit_log") as batch_op:
        batch_op.drop_column("event_hash")
        batch_op.drop_column("prev_hash")

    op.drop_index("ix_outbox_status_lease", table_name="outbox_events")
    with op.batch_alter_table("outbox_events") as batch_op:
        batch_op.drop_column("fence_token")
        batch_op.drop_column("lease_expires_at")
        batch_op.drop_column("lease_owner")

    op.drop_index("ix_rx_items_prescription_id", table_name="prescription_items")
    op.drop_table("prescription_items")

    op.drop_index("ix_idem_prescription_id", table_name="idempotency_keys")
    op.drop_table("idempotency_keys")
