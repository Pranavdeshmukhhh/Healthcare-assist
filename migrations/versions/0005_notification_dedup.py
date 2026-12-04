"""DB-backed multi-tenant notification_dedup table with strict PostgreSQL RLS.

Revision ID: 0005_notification_dedup
Revises: 0004_composite_fks_and_rls_roles
Create Date: 2026-12-04
"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

from app.infrastructure.rls import build_enable_rls_statements

revision: str = "0005_notification_dedup"
down_revision: str | Sequence[str] | None = "0004_composite_fks_and_rls_roles"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    bind = op.get_bind()
    op.create_table(
        "notification_dedup",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "organization_id",
            sa.String(length=64),
            nullable=False,
            server_default="clinic_default",
        ),
        sa.Column("dedup_key", sa.String(length=200), nullable=False),
        sa.Column("created_at", sa.String(length=64), nullable=False),
        sa.ForeignKeyConstraint(
            ["organization_id"],
            ["organizations.id"],
            name="fk_notif_dedup_org_id",
            ondelete="RESTRICT",
        ),
        sa.UniqueConstraint("organization_id", "dedup_key", name="uq_notif_dedup_org_key"),
    )
    op.create_index("ix_notif_dedup_org", "notification_dedup", ["organization_id"])

    if bind.dialect.name == "postgresql":
        for stmt in build_enable_rls_statements("notification_dedup"):
            bind.execute(sa.text(stmt))
        bind.execute(
            sa.text(
                """
                DO $$
                BEGIN
                    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clinic_app') THEN
                        GRANT SELECT, INSERT, UPDATE, DELETE ON TABLE notification_dedup TO clinic_app;
                        GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO clinic_app;
                    END IF;
                END
                $$;
                """
            )
        )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        bind.execute(
            sa.text("DROP POLICY IF EXISTS tenant_isolation_notification_dedup ON notification_dedup")
        )
        bind.execute(sa.text("ALTER TABLE notification_dedup NO FORCE ROW LEVEL SECURITY"))
        bind.execute(sa.text("ALTER TABLE notification_dedup DISABLE ROW LEVEL SECURITY"))
    op.drop_index("ix_notif_dedup_org", table_name="notification_dedup")
    op.drop_table("notification_dedup")
