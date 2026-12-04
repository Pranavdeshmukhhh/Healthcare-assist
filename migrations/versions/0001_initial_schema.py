"""Initial PostgreSQL + SQLite schema with optimistic locking, stock ledger, and outbox.

Revision ID: 0001_initial_schema
Revises:
Create Date: 2026-12-04
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0001_initial_schema"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "users",
        sa.Column("username", sa.String(length=64), primary_key=True),
        sa.Column("password_hash", sa.String(length=255), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.CheckConstraint("role IN ('doctor', 'pharmacist', 'owner')", name="ck_users_role"),
    )

    op.create_table(
        "patient_profiles",
        sa.Column("patient_id", sa.String(length=64), primary_key=True),
        sa.Column("allergies_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("current_meds_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
    )

    op.create_table(
        "prescriptions",
        sa.Column("prescription_id", sa.String(length=64), primary_key=True),
        sa.Column("patient_id", sa.String(length=64), nullable=False),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("dosage", sa.String(length=255), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("allergies_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("current_meds_json", sa.Text(), nullable=False, server_default="[]"),
    )
    op.create_index("ix_prescriptions_patient_id", "prescriptions", ["patient_id"])
    op.create_index("ix_prescriptions_status_created", "prescriptions", ["status", "created_at"])

    op.create_table(
        "inventory",
        sa.Column("medicine_name", sa.String(length=160), primary_key=True),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("reorder_threshold", sa.Integer(), nullable=False),
        sa.CheckConstraint("quantity >= 0", name="ck_inventory_non_negative"),
    )

    op.create_table(
        "inventory_movements",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "medicine_name",
            sa.String(length=160),
            sa.ForeignKey("inventory.medicine_name", ondelete="RESTRICT"),
            nullable=False,
        ),
        sa.Column("prescription_id", sa.String(length=64), nullable=True),
        sa.Column("quantity_delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False, unique=True),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
    )
    op.create_index("ix_inv_mov_medicine", "inventory_movements", ["medicine_name"])
    op.create_index("ix_inv_mov_rx", "inventory_movements", ["prescription_id"])

    op.create_table(
        "audit_log",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column("timestamp", sa.String(length=64), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("entity", sa.String(length=64), nullable=True),
        sa.Column("entity_id", sa.String(length=64), nullable=True),
        sa.Column("details_json", sa.Text(), nullable=True),
    )
    op.create_index("ix_audit_timestamp", "audit_log", ["timestamp"])

    op.create_table(
        "drug_cache",
        sa.Column("drug_key", sa.String(length=160), primary_key=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("fetched_at", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.String(length=64), nullable=False),
    )

    op.create_table(
        "seeded_patients",
        sa.Column("patient_id", sa.String(length=128), primary_key=True),
        sa.Column("seeded_at", sa.String(length=64), nullable=False),
    )

    op.create_table(
        "outbox_events",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("aggregate_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False, unique=True),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.String(length=64), nullable=False),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("processed_at", sa.String(length=64), nullable=True),
    )
    op.create_index("ix_outbox_status_retry", "outbox_events", ["status", "next_retry_at"])
    op.create_index("ix_outbox_aggregate_id", "outbox_events", ["aggregate_id"])


def downgrade() -> None:
    op.drop_table("outbox_events")
    op.drop_table("seeded_patients")
    op.drop_table("drug_cache")
    op.drop_table("audit_log")
    op.drop_table("inventory_movements")
    op.drop_table("inventory")
    op.drop_table("prescriptions")
    op.drop_table("patient_profiles")
    op.drop_table("users")
