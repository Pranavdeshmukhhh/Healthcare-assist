"""
PostgreSQL Row-Level Security (RLS) policy management and per-transaction scoping.

On PostgreSQL:
  - Migrations `0003_multi_tenant` / `0004_composite_fks_and_rls_roles` enable & force RLS
    on all tenant-scoped tables, strictly matching:
      `organization_id = NULLIF(current_setting('app.current_org_id', true), '')`.
  - No `app.rls_bypass` GUC exists; runtime sessions connect as restricted role `clinic_app`
    (`NOBYPASSRLS`) and every `UnitOfWork` sets `app.current_org_id` via `set_config(..., true)`
    and resets it on exit.

On SQLite:
  - SQLite has no native RLS; all queries remain explicitly filtered in repository SQL
    and `apply_rls_context` / `reset_rls_context` are clean no-ops.
"""
from __future__ import annotations

from sqlalchemy import Connection, text
from sqlalchemy.orm import Session

RLS_TABLES: tuple[str, ...] = (
    "users",
    "patient_profiles",
    "prescriptions",
    "prescription_items",
    "inventory",
    "inventory_movements",
    "idempotency_keys",
    "audit_log",
    "outbox_events",
    "notification_dedup",
)


def build_enable_rls_statements(table: str) -> tuple[str, ...]:
    """Return ordered PostgreSQL DDL statements enforcing strict tenant isolation on `table`."""
    policy = f"tenant_isolation_{table}"
    return (
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
        f"DROP POLICY IF EXISTS {policy} ON {table}",
        (
            f"CREATE POLICY {policy} ON {table} "
            "FOR ALL TO PUBLIC "
            "USING (organization_id = NULLIF(current_setting('app.current_org_id', true), '')) "
            "WITH CHECK (organization_id = NULLIF(current_setting('app.current_org_id', true), ''))"
        ),
    )


def enable_rls_policies(bind: Connection) -> None:
    """Enable and force strict tenant isolation RLS policies when running against PostgreSQL."""
    if bind.dialect.name != "postgresql":
        return
    for table in RLS_TABLES:
        if bind.execute(text("SELECT to_regclass(:tbl)"), {"tbl": f"public.{table}"}).scalar() is None:
            continue
        for stmt in build_enable_rls_statements(table):
            bind.execute(text(stmt))


def disable_rls_policies(bind: Connection) -> None:
    """Drop tenant isolation RLS policies and disable RLS on PostgreSQL downgrade."""
    if bind.dialect.name != "postgresql":
        return
    for table in reversed(RLS_TABLES):
        if bind.execute(text("SELECT to_regclass(:tbl)"), {"tbl": f"public.{table}"}).scalar() is None:
            continue
        bind.execute(text(f"DROP POLICY IF EXISTS tenant_isolation_{table} ON {table}"))
        bind.execute(text(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY"))
        bind.execute(text(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY"))


def apply_rls_context(
    session: Session,
    *,
    organization_id: str | None,
) -> None:
    """Set transaction-local (`SET LOCAL` equivalent) PostgreSQL `app.current_org_id` GUC."""
    bind = session.get_bind()
    if bind.dialect.name != "postgresql":
        return
    org_val = (organization_id or "").strip()
    session.execute(text("SELECT set_config('app.current_org_id', :o, true)"), {"o": org_val})


def reset_rls_context(session: Session) -> None:
    """Best-effort cleanup of RLS tenant GUC prior to connection pool check-in."""
    try:
        bind = session.get_bind()
        if bind.dialect.name != "postgresql":
            return
        if session.in_transaction():
            session.execute(text("SELECT set_config('app.current_org_id', '', true)"))
    except Exception:
        pass
