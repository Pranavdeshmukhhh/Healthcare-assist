"""Composite cross-tenant foreign keys, strict RLS policies, and auth_lookup_user RPC.

Revision ID: 0004_composite_fks_and_rls_roles
Revises: 0003_multi_tenant
Create Date: 2026-12-04
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.infrastructure.rls import enable_rls_policies

revision: str = "0004_composite_fks_and_rls_roles"
down_revision: str | Sequence[str] | None = "0003_multi_tenant"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_DEFAULT_ORG_ID = "clinic_default"


def _upgrade_sqlite(bind: sa.Connection) -> None:
    """SQLite-safe table rebuilds enforcing composite cross-tenant FKs."""
    # 1. Strip legacy single-col FK from prescription_items so prescriptions can be rebuilt cleanly
    op.create_table(
        "_tmp_v7_rx_items_1",
        sa.Column("item_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default=_DEFAULT_ORG_ID,
        ),
        sa.Column("prescription_id", sa.String(length=64), nullable=False),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("dosage", sa.String(length=255), nullable=False),
        sa.Column("item_status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_rx_items_org_id",
            ondelete="RESTRICT",
        ),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v7_rx_items_1 (
                item_id, organization_id, prescription_id, medicine_name, dosage, item_status
            )
            SELECT item_id, organization_id, prescription_id, medicine_name, dosage, item_status
            FROM prescription_items
            """
        )
    )
    op.drop_table("prescription_items")
    op.rename_table("_tmp_v7_rx_items_1", "prescription_items")

    # 2. Rebuild prescriptions with UniqueConstraint("organization_id", "prescription_id")
    op.create_table(
        "_tmp_v7_prescriptions",
        sa.Column("prescription_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default=_DEFAULT_ORG_ID,
        ),
        sa.Column("patient_id", sa.String(length=64), nullable=False),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("dosage", sa.String(length=255), nullable=False),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column("status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.Column("version", sa.Integer(), nullable=False, server_default="1"),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.Column("allergies_json", sa.Text(), nullable=False, server_default="[]"),
        sa.Column("current_meds_json", sa.Text(), nullable=False, server_default="[]"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_prescriptions_org_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "prescription_id", name="uq_prescriptions_org_id"),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v7_prescriptions (
                prescription_id, organization_id, patient_id, medicine_name, dosage,
                notes, status, version, created_at, allergies_json, current_meds_json
            )
            SELECT prescription_id, organization_id, patient_id, medicine_name, dosage,
                   notes, status, version, created_at, allergies_json, current_meds_json
            FROM prescriptions
            """
        )
    )
    op.drop_table("prescriptions")
    op.rename_table("_tmp_v7_prescriptions", "prescriptions")
    op.create_index("ix_prescriptions_patient_id", "prescriptions", ["patient_id"])
    op.create_index("ix_prescriptions_status_created", "prescriptions", ["status", "created_at"])
    op.create_index(
        "ix_prescriptions_org_patient", "prescriptions", ["organization_id", "patient_id"]
    )
    op.create_index(
        "ix_prescriptions_org_status_created",
        "prescriptions",
        ["organization_id", "status", "created_at"],
    )

    # 3. Rebuild prescription_items with composite FK -> prescriptions(organization_id, prescription_id)
    op.create_table(
        "_tmp_v7_rx_items_2",
        sa.Column("item_id", sa.String(length=64), primary_key=True),
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default=_DEFAULT_ORG_ID,
        ),
        sa.Column("prescription_id", sa.String(length=64), nullable=False),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("dosage", sa.String(length=255), nullable=False),
        sa.Column("item_status", sa.String(length=32), nullable=False, server_default="draft"),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_rx_items_org_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "prescription_id"],
            ["prescriptions.organization_id", "prescriptions.prescription_id"],
            name="fk_rx_items_org_prescription",
            ondelete="CASCADE",
        ),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v7_rx_items_2 (
                item_id, organization_id, prescription_id, medicine_name, dosage, item_status
            )
            SELECT item_id, organization_id, prescription_id, medicine_name, dosage, item_status
            FROM prescription_items
            """
        )
    )
    op.drop_table("prescription_items")
    op.rename_table("_tmp_v7_rx_items_2", "prescription_items")
    op.create_index("ix_rx_items_prescription_id", "prescription_items", ["prescription_id"])
    op.create_index(
        "ix_rx_items_org_rx", "prescription_items", ["organization_id", "prescription_id"]
    )

    # 4. Rebuild inventory_movements with composite FK -> prescriptions(organization_id, prescription_id)
    op.create_table(
        "_tmp_v7_inv_mov",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default=_DEFAULT_ORG_ID,
        ),
        sa.Column("medicine_name", sa.String(length=160), nullable=False),
        sa.Column("prescription_id", sa.String(length=64), nullable=True),
        sa.Column("quantity_delta", sa.Integer(), nullable=False),
        sa.Column("reason", sa.String(length=64), nullable=False),
        sa.Column("idempotency_key", sa.String(length=160), nullable=False),
        sa.Column("actor", sa.String(length=64), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_inv_mov_org_id",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "medicine_name"],
            ["inventory.organization_id", "inventory.medicine_name"],
            name="fk_inv_mov_org_medicine",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["organization_id", "prescription_id"],
            ["prescriptions.organization_id", "prescriptions.prescription_id"],
            name="fk_inv_mov_org_prescription",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "idempotency_key", name="uq_inv_mov_org_idem"),
    )
    bind.execute(
        sa.text(
            """
            INSERT INTO _tmp_v7_inv_mov (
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
    op.rename_table("_tmp_v7_inv_mov", "inventory_movements")
    op.create_index("ix_inv_mov_medicine", "inventory_movements", ["medicine_name"])
    op.create_index("ix_inv_mov_rx", "inventory_movements", ["prescription_id"])
    op.create_index(
        "ix_inv_mov_org_rx", "inventory_movements", ["organization_id", "prescription_id"]
    )


def _upgrade_postgres(bind: sa.Connection) -> None:
    insp = sa.inspect(bind)

    op.create_unique_constraint(
        "uq_prescriptions_org_id", "prescriptions", ["organization_id", "prescription_id"]
    )

    for fk in insp.get_foreign_keys("prescription_items"):
        if fk.get("referred_table") == "prescriptions" and fk.get("name"):
            op.drop_constraint(fk["name"], "prescription_items", type_="foreignkey")

    op.create_foreign_key(
        "fk_rx_items_org_prescription",
        "prescription_items",
        "prescriptions",
        ["organization_id", "prescription_id"],
        ["organization_id", "prescription_id"],
        ondelete="CASCADE",
    )
    op.create_foreign_key(
        "fk_inv_mov_org_prescription",
        "inventory_movements",
        "prescriptions",
        ["organization_id", "prescription_id"],
        ["organization_id", "prescription_id"],
        ondelete="RESTRICT",
    )

    # Re-apply strict RLS policies (zero app.rls_bypass escape hatch)
    enable_rls_policies(bind)

    # SECURITY DEFINER auth lookup so `clinic_app` (`NOBYPASSRLS`) can resolve user org on login
    bind.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION auth_lookup_user(p_username VARCHAR)
            RETURNS TABLE (
                username VARCHAR,
                organization_id VARCHAR,
                password_hash VARCHAR,
                role VARCHAR
            )
            LANGUAGE sql
            SECURITY DEFINER
            STABLE
            SET search_path = public
            AS $$
                SELECT u.username, u.organization_id, u.password_hash, u.role
                FROM users u
                WHERE u.username = p_username
                LIMIT 1;
            $$;
            """
        )
    )
    bind.execute(sa.text("REVOKE ALL ON FUNCTION auth_lookup_user(VARCHAR) FROM PUBLIC"))
    bind.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clinic_app') THEN
                    GRANT USAGE ON SCHEMA public TO clinic_app;
                    GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO clinic_app;
                    GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO clinic_app;
                    REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE alembic_version FROM clinic_app;
                    GRANT SELECT ON TABLE alembic_version TO clinic_app;
                    GRANT EXECUTE ON FUNCTION auth_lookup_user(VARCHAR) TO clinic_app;
                END IF;
            END
            $$;
            """
        )
    )


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        _upgrade_sqlite(bind)
    else:
        _upgrade_postgres(bind)


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "sqlite":
        with op.batch_alter_table("inventory_movements") as batch_op:
            batch_op.drop_constraint("fk_inv_mov_org_prescription", type_="foreignkey")
        with op.batch_alter_table("prescription_items") as batch_op:
            batch_op.drop_constraint("fk_rx_items_org_prescription", type_="foreignkey")
            batch_op.create_foreign_key(
                "fk_rx_items_prescription_id",
                "prescriptions",
                ["prescription_id"],
                ["prescription_id"],
                ondelete="CASCADE",
            )
        with op.batch_alter_table("prescriptions") as batch_op:
            batch_op.drop_constraint("uq_prescriptions_org_id", type_="unique")
    else:
        bind.execute(sa.text("DROP FUNCTION IF EXISTS auth_lookup_user(VARCHAR)"))
        op.drop_constraint(
            "fk_inv_mov_org_prescription", "inventory_movements", type_="foreignkey"
        )
        op.drop_constraint(
            "fk_rx_items_org_prescription", "prescription_items", type_="foreignkey"
        )
        op.create_foreign_key(
            None,
            "prescription_items",
            "prescriptions",
            ["prescription_id"],
            ["prescription_id"],
            ondelete="CASCADE",
        )
        op.drop_constraint("uq_prescriptions_org_id", "prescriptions", type_="unique")
