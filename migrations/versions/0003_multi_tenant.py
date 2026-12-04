"""Multi-tenant organization isolation, trace context on outbox, and PostgreSQL RLS.

Revision ID: 0003_multi_tenant
Revises: 0002_idempotency_and_hardening
Create Date: 2026-12-04
"""
from __future__ import annotations

import datetime
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.infrastructure.rls import disable_rls_policies, enable_rls_policies

revision: str = "0003_multi_tenant"
down_revision: str | Sequence[str] | None = "0002_idempotency_and_hardening"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DEFAULT_ORG_ID = "clinic_default"
_DEFAULT_ORG_NAME = "Default Family Clinic"


def _org_col() -> sa.Column[str]:
    return sa.Column(
        "organization_id",
        sa.String(length=64),
        nullable=False,
        server_default=_DEFAULT_ORG_ID,
    )


def _upgrade_sqlite(bind: sa.Connection) -> None:
    """SQLite-safe table rebuilds via SQLAlchemy DDL matching ORM models 1:1."""
    # 1. Temporarily rebuild inventory_movements without legacy single-col FK pointing to inventory
    op.create_table(
        "_tmp_v6_inv_mov",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        _org_col(),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("prescription_id", sa.String(length=64), nullable=True),
        sa.Column("quantity_delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="fk_inv_mov_org_id", ondelete="RESTRICT"
        ),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_inv_mov_org_idem"),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v6_inv_mov (
                id, organization_id, medicine_name, prescription_id,
                quantity_delta, reason, idempotency_key, actor, created_at
            )
            SELECT id, 'clinic_default', medicine_name, prescription_id,
                   quantity_delta, reason, idempotency_key, actor, created_at
            FROM inventory_movements
            """
        )
    )
    op.drop_table("inventory_movements")
    op.rename_table("_tmp_v6_inv_mov", "inventory_movements")

    # 2. Rebuild inventory with composite PK (organization_id, medicine_name)
    op.create_table(
        "_tmp_v6_inventory",
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default=_DEFAULT_ORG_ID,
            primary_key=True,
        ),
        sa.Column("medicine_name", sa.String(length=160), nullable=False, primary_key=True),
        sa.Column("quantity", sa.Integer(), nullable=False),
        sa.Column("reorder_threshold", sa.Integer(), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="fk_inventory_org_id", ondelete="RESTRICT"
        ),
        sa.CheckConstraint("quantity >= 0", name="ck_inventory_non_negative"),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v6_inventory (organization_id, medicine_name, quantity, reorder_threshold)
            SELECT 'clinic_default', medicine_name, quantity, reorder_threshold
            FROM inventory
            """
        )
    )
    op.drop_table("inventory")
    op.rename_table("_tmp_v6_inventory", "inventory")

    # 3. Rebuild inventory_movements with composite FK to inventory + indexes
    op.create_table(
        "_tmp_v6_inv_mov2",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        _org_col(),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("prescription_id", sa.String(length=64), nullable=True),
        sa.Column("quantity_delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"], ["organizations.id"], name="fk_inv_mov_org_id", ondelete="RESTRICT"
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "medicine_name"],
            ["inventory.organization_id", "inventory.medicine_name"],
            name="fk_inv_mov_org_medicine",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_inv_mov_org_idem"),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v6_inv_mov2 (
                id, organization_id, medicine_name, prescription_id,
                quantity_delta, reason, idempotency_key, actor, created_at
            )
            SELECT id, organization_id, medicine_name, prescription_id,
                   quantity_delta, reason, idempotency_key, actor, created_at
            FROM inventory_movements
            """
        )
    )
    op.drop_table("inventory_movements")
    op.rename_table("_tmp_v6_inv_mov2", "inventory_movements")
    op.create_index("ix_inv_mov_medicine", "inventory_movements", ["medicine_name"])
    op.create_index("ix_inv_mov_rx", "inventory_movements", ["prescription_id"])
    op.create_index(
        "ix_inv_mov_org_rx", "inventory_movements", ["organization_id", "prescription_id"]
    )

    # 4. users
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(_org_col())
        batch_op.create_foreign_key(
            "fk_users_org_id", "organizations", ["organization_id"], ["id"], ondelete="RESTRICT"
        )
    op.create_index("ix_users_org_id", "users", ["organization_id"])

    # 5. patient_profiles -> composite PK (organization_id, patient_id)
    op.create_table(
        "_tmp_v6_patient_profiles",
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default=_DEFAULT_ORG_ID,
            primary_key=True,
        ),
        sa.Column("patient_id", sa.String(length=64), nullable=False, primary_key=True),
        sa.Column("allergies_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("current_meds_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("updated_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_patient_profiles_org_id",
            ondelete="RESTRICT",
        ),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v6_patient_profiles (
                organization_id, patient_id, allergies_json, current_meds_json, updated_at
            )
            SELECT 'clinic_default', patient_id, allergies_json, current_meds_json, updated_at
            FROM patient_profiles
            """
        )
    )
    op.drop_table("patient_profiles")
    op.rename_table("_tmp_v6_patient_profiles", "patient_profiles")
    op.create_index("ix_patient_profiles_org", "patient_profiles", ["organization_id"])

    # 6. prescriptions
    with op.batch_alter_table("prescriptions") as batch_op:
        batch_op.add_column(_org_col())
        batch_op.create_foreign_key(
            "fk_prescriptions_org_id",
            "organizations",
            ["organization_id"],
            ["id"],
            ondelete="RESTRICT",
        )
    op.create_index("ix_prescriptions_org_patient", "prescriptions", ["organization_id", "patient_id"])
    op.create_index(
        "ix_prescriptions_org_status_created",
        "prescriptions",
        ["organization_id", "status", "created_at"],
    )

    # 7. prescription_items
    with op.batch_alter_table("prescription_items") as batch_op:
        batch_op.add_column(_org_col())
        batch_op.create_foreign_key(
            "fk_rx_items_org_id",
            "organizations",
            ["organization_id"],
            ["id"],
            ondelete="RESTRICT",
        )
    op.create_index("ix_rx_items_org_rx", "prescription_items", ["organization_id", "prescription_id"])

    # 8. idempotency_keys -> composite PK (organization_id, key)
    op.create_table(
        "_tmp_v6_idempotency_keys",
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default=_DEFAULT_ORG_ID,
            primary_key=True,
        ),
        sa.Column("key", sa.String(length=160), nullable=False, primary_key=True),
        sa.Column("operation", sa.String(length=64), nullable=False),
        sa.Column("prescription_id", sa.String(length=64), nullable=False),
        sa.Column("request_hash", sa.String(length=64), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="in_progress"),
        sa.Column("response_json", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_idempotency_keys_org_id",
            ondelete="RESTRICT",
        ),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v6_idempotency_keys (
                organization_id, key, operation, prescription_id,
                request_hash, status, response_json, created_at
            )
            SELECT 'clinic_default', key, operation, prescription_id,
                   request_hash, status, response_json, created_at
            FROM idempotency_keys
            """
        )
    )
    op.drop_table("idempotency_keys")
    op.rename_table("_tmp_v6_idempotency_keys", "idempotency_keys")
    op.create_index("ix_idem_prescription_id", "idempotency_keys", ["prescription_id"])
    op.create_index("ix_idem_org_rx", "idempotency_keys", ["organization_id", "prescription_id"])

    # 9. audit_log (preserve existing prev_hash and event_hash!)
    with op.batch_alter_table("audit_log") as batch_op:
        batch_op.add_column(_org_col())
        batch_op.create_foreign_key(
            "fk_audit_log_org_id",
            "organizations",
            ["organization_id"],
            ["id"],
            ondelete="RESTRICT",
        )
    op.create_index("ix_audit_org_id", "audit_log", ["organization_id", "id"])

    # 10. outbox_events -> remove legacy single-col unique, add org + trace_id + traceparent + scoped uq
    op.create_table(
        "_tmp_v6_outbox_events",
        sa.Column("id", sa.String(length=64), primary_key=True),
        _org_col(),
        sa.Column("event_type", sa.String(length=64), nullable=False),
        sa.Column("aggregate_id", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("payload_json", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="pending"),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_retry_at", sa.String(length=64), nullable=False),
        sa.Column("lease_owner", sa.String(length=64), nullable=True),
        sa.Column("lease_expires_at", sa.String(length=64), nullable=True),
        sa.Column("fence_token", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("trace_id", sa.String(length=64), nullable=True),
        sa.Column("traceparent", sa.String(length=128), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("processed_at", sa.String(length=64), nullable=True),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_outbox_events_org_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_outbox_org_idem"),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v6_outbox_events (
                id, organization_id, event_type, aggregate_id, idempotency_key,
                payload_json, status, attempt_count, next_retry_at,
                lease_owner, lease_expires_at, fence_token, trace_id, traceparent,
                last_error, created_at, processed_at
            )
            SELECT id, 'clinic_default', event_type, aggregate_id, idempotency_key,
                   payload_json, status, attempt_count, next_retry_at,
                   lease_owner, lease_expires_at, fence_token, NULL, NULL,
                   last_error, created_at, processed_at
            FROM outbox_events
            """
        )
    )
    op.drop_table("outbox_events")
    op.rename_table("_tmp_v6_outbox_events", "outbox_events")
    op.create_index("ix_outbox_status_retry", "outbox_events", ["status", "next_retry_at"])
    op.create_index("ix_outbox_status_lease", "outbox_events", ["status", "lease_expires_at"])
    op.create_index("ix_outbox_aggregate_id", "outbox_events", ["aggregate_id"])
    op.create_index(
        "ix_outbox_org_status_retry", "outbox_events", ["organization_id", "status", "next_retry_at"]
    )


def _upgrade_postgres(bind: sa.Connection) -> None:
    insp = sa.inspect(bind)

    # 1. inventory_movements drop old FK/UQ + add organization_id
    inv_mov_fks = [fk["name"] for fk in insp.get_foreign_keys("inventory_movements") if fk.get("name")]
    inv_mov_uqs = [
        uc["name"] for uc in insp.get_unique_constraints("inventory_movements") if uc.get("name")
    ]
    for fk_name in inv_mov_fks:
        op.drop_constraint(fk_name, "inventory_movements", type_="foreignkey")
    for uq_name in inv_mov_uqs:
        op.drop_constraint(uq_name, "inventory_movements", type_="unique")
    op.add_column("inventory_movements", _org_col())
    op.create_foreign_key(
        "fk_inv_mov_org_id",
        "inventory_movements",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_inv_mov_org_idem", "inventory_movements", ["organization_id", "idempotency_key"]
    )
    op.create_index(
        "ix_inv_mov_org_rx", "inventory_movements", ["organization_id", "prescription_id"]
    )

    # 2. inventory composite PK
    inv_pk = insp.get_pk_constraint("inventory").get("name")
    if inv_pk:
        op.drop_constraint(inv_pk, "inventory", type_="primary")
    op.add_column("inventory", _org_col())
    op.create_primary_key("pk_inventory", "inventory", ["organization_id", "medicine_name"])
    op.create_foreign_key(
        "fk_inventory_org_id",
        "inventory",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )

    # 3. inventory_movements composite FK -> inventory
    op.create_foreign_key(
        "fk_inv_mov_org_medicine",
        "inventory_movements",
        "inventory",
        ["organization_id", "medicine_name"],
        ["organization_id", "medicine_name"],
        ondelete="RESTRICT",
    )

    # 4. users
    op.add_column("users", _org_col())
    op.create_foreign_key(
        "fk_users_org_id", "users", "organizations", ["organization_id"], ["id"], ondelete="RESTRICT"
    )
    op.create_index("ix_users_org_id", "users", ["organization_id"])

    # 5. patient_profiles
    pp_pk = insp.get_pk_constraint("patient_profiles").get("name")
    if pp_pk:
        op.drop_constraint(pp_pk, "patient_profiles", type_="primary")
    op.add_column("patient_profiles", _org_col())
    op.create_primary_key("pk_patient_profiles", "patient_profiles", ["organization_id", "patient_id"])
    op.create_foreign_key(
        "fk_patient_profiles_org_id",
        "patient_profiles",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_patient_profiles_org", "patient_profiles", ["organization_id"])

    # 6. prescriptions
    op.add_column("prescriptions", _org_col())
    op.create_foreign_key(
        "fk_prescriptions_org_id",
        "prescriptions",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_prescriptions_org_patient", "prescriptions", ["organization_id", "patient_id"])
    op.create_index(
        "ix_prescriptions_org_status_created",
        "prescriptions",
        ["organization_id", "status", "created_at"],
    )

    # 7. prescription_items
    op.add_column("prescription_items", _org_col())
    op.create_foreign_key(
        "fk_rx_items_org_id",
        "prescription_items",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_rx_items_org_rx", "prescription_items", ["organization_id", "prescription_id"])

    # 8. idempotency_keys
    ik_pk = insp.get_pk_constraint("idempotency_keys").get("name")
    if ik_pk:
        op.drop_constraint(ik_pk, "idempotency_keys", type_="primary")
    op.add_column("idempotency_keys", _org_col())
    op.create_primary_key("pk_idempotency_keys", "idempotency_keys", ["organization_id", "key"])
    op.create_foreign_key(
        "fk_idempotency_keys_org_id",
        "idempotency_keys",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_idem_org_rx", "idempotency_keys", ["organization_id", "prescription_id"])

    # 9. audit_log
    op.add_column("audit_log", _org_col())
    op.create_foreign_key(
        "fk_audit_log_org_id",
        "audit_log",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_audit_org_id", "audit_log", ["organization_id", "id"])

    # 10. outbox_events
    outbox_uqs = [
        uc["name"] for uc in insp.get_unique_constraints("outbox_events") if uc.get("name")
    ]
    for uq_name in outbox_uqs:
        op.drop_constraint(uq_name, "outbox_events", type_="unique")
    op.add_column("outbox_events", _org_col())
    op.add_column("outbox_events", sa.Column("trace_id", sa.String(length=64), nullable=True))
    op.add_column("outbox_events", sa.Column("traceparent", sa.String(length=128), nullable=True))
    op.create_foreign_key(
        "fk_outbox_events_org_id",
        "outbox_events",
        "organizations",
        ["organization_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_unique_constraint(
        "uq_outbox_org_idem", "outbox_events", ["organization_id", "idempotency_key"]
    )
    op.create_index(
        "ix_outbox_org_status_retry", "outbox_events", ["organization_id", "status", "next_retry_at"]
    )

    enable_rls_policies(bind)


def upgrade() -> None:
    bind = op.get_bind()
    op.create_table(
        "organizations",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column("name", sa.String(length=160), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
    )
    now_iso = datetime.datetime.now(datetime.UTC).isoformat()
    bind.execute(
        sa.text("INSERT INTO organizations (id, name, created_at) VALUES (:id, :name, :ts)"),
        {"id": _DEFAULT_ORG_ID, "name": _DEFAULT_ORG_NAME, "ts": now_iso},
    )

    if bind.dialect.name == "sqlite":
        _upgrade_sqlite(bind)
    else:
        _upgrade_postgres(bind)


def downgrade() -> None:
    bind = op.get_bind()
    disable_rls_policies(bind)

    op.drop_index("ix_outbox_org_status_retry", table_name="outbox_events")
    with op.batch_alter_table("outbox_events") as batch_op:
        batch_op.drop_constraint("uq_outbox_org_idem", type_="unique")
        batch_op.drop_constraint("fk_outbox_events_org_id", type_="foreignkey")
        batch_op.drop_column("traceparent")
        batch_op.drop_column("trace_id")
        batch_op.drop_column("organization_id")

    op.drop_index("ix_audit_org_id", table_name="audit_log")
    with op.batch_alter_table("audit_log") as batch_op:
        batch_op.drop_constraint("fk_audit_log_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    op.drop_index("ix_idem_org_rx", table_name="idempotency_keys")
    with op.batch_alter_table("idempotency_keys") as batch_op:
        batch_op.drop_constraint("fk_idempotency_keys_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    op.drop_index("ix_rx_items_org_rx", table_name="prescription_items")
    with op.batch_alter_table("prescription_items") as batch_op:
        batch_op.drop_constraint("fk_rx_items_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    op.drop_index("ix_prescriptions_org_status_created", table_name="prescriptions")
    op.drop_index("ix_prescriptions_org_patient", table_name="prescriptions")
    with op.batch_alter_table("prescriptions") as batch_op:
        batch_op.drop_constraint("fk_prescriptions_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    op.drop_index("ix_patient_profiles_org", table_name="patient_profiles")
    with op.batch_alter_table("patient_profiles") as batch_op:
        batch_op.drop_constraint("fk_patient_profiles_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    op.drop_index("ix_users_org_id", table_name="users")
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_constraint("fk_users_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    op.drop_index("ix_inv_mov_org_rx", table_name="inventory_movements")
    with op.batch_alter_table("inventory_movements") as batch_op:
        batch_op.drop_constraint("fk_inv_mov_org_medicine", type_="foreignkey")
        batch_op.drop_constraint("uq_inv_mov_org_idem", type_="unique")
        batch_op.drop_constraint("fk_inv_mov_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    with op.batch_alter_table("inventory") as batch_op:
        batch_op.drop_constraint("fk_inventory_org_id", type_="foreignkey")
        batch_op.drop_column("organization_id")

    op.drop_table("organizations")
