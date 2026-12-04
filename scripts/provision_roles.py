#!/usr/bin/env python3
"""
Repeatable PostgreSQL least-privilege role provisioning & password synchronization.

Executed after `alembic upgrade head` by Docker Compose `migrate` and GitHub Actions CI so:
  1. `clinic_app` exists with LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS.
  2. `ALTER ROLE clinic_app WITH PASSWORD ...` rotates/syncs credentials on every deploy,
     including existing persistent `postgres_data` volumes.
  3. DML grants cover all migrated app tables/sequences while `alembic_version` is strictly
     locked down to `SELECT` only (`REVOKE INSERT, UPDATE, DELETE, TRUNCATE`).
"""
from __future__ import annotations

import argparse
import os
import sys
from typing import Any


def _to_libpq_url(url: str) -> str:
    raw = url.strip()
    if raw.startswith("postgresql+psycopg://"):
        return "postgresql://" + raw[len("postgresql+psycopg://"):]
    if raw.startswith("postgres://"):
        return "postgresql://" + raw[len("postgres://"):]
    return raw


def provision_roles(
    *,
    migration_database_url: str,
    clinic_app_password: str,
    owner_user: str | None = None,
    app_role: str = "clinic_app",
) -> None:
    """Idempotently provision/rotate `clinic_app` and lock down `alembic_version`."""
    url = (migration_database_url or "").strip()
    if not url or url.startswith("sqlite"):
        return

    pw = (clinic_app_password or "").strip()
    if not pw:
        raise RuntimeError("CLINIC_APP_PASSWORD must be non-empty when provisioning PostgreSQL roles")

    import psycopg
    from psycopg import sql

    libpq_url = _to_libpq_url(url)
    with psycopg.connect(libpq_url, autocommit=True) as conn:
        resolved_owner = (owner_user or "").strip()
        if not resolved_owner:
            row = conn.execute("SELECT current_user").fetchone()
            resolved_owner = str(row[0]) if row else "clinic"

        role_ident = sql.Identifier(app_role)
        owner_ident = sql.Identifier(resolved_owner)

        exists_row: Any = conn.execute(
            "SELECT 1 FROM pg_roles WHERE rolname = %s", (app_role,)
        ).fetchone()
        if exists_row is None:
            conn.execute(
                sql.SQL(
                    "CREATE ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                ).format(role_ident)
            )
        else:
            conn.execute(
                sql.SQL(
                    "ALTER ROLE {} LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOBYPASSRLS"
                ).format(role_ident)
            )

        conn.execute(
            sql.SQL("ALTER ROLE {} WITH PASSWORD {}").format(role_ident, sql.Literal(pw))
        )

        conn.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM PUBLIC"))
        conn.execute(sql.SQL("REVOKE CREATE ON SCHEMA public FROM {}").format(role_ident))
        conn.execute(sql.SQL("GRANT USAGE ON SCHEMA public TO {}").format(role_ident))
        conn.execute(
            sql.SQL("GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {}").format(
                role_ident
            )
        )
        conn.execute(
            sql.SQL("GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {}").format(role_ident)
        )
        conn.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {}"
            ).format(owner_ident, role_ident)
        )
        conn.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES FOR ROLE {} IN SCHEMA public "
                "GRANT USAGE, SELECT ON SEQUENCES TO {}"
            ).format(owner_ident, role_ident)
        )

        alembic_tbl = conn.execute("SELECT to_regclass('public.alembic_version')").fetchone()
        if alembic_tbl and alembic_tbl[0] is not None:
            conn.execute(
                sql.SQL(
                    "REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE alembic_version FROM {}"
                ).format(role_ident)
            )
            conn.execute(
                sql.SQL("GRANT SELECT ON TABLE alembic_version TO {}").format(role_ident)
            )

        auth_fn = conn.execute(
            "SELECT to_regprocedure('auth_lookup_user(character varying)')"
        ).fetchone()
        if auth_fn and auth_fn[0] is not None:
            conn.execute(
                sql.SQL("GRANT EXECUTE ON FUNCTION auth_lookup_user(VARCHAR) TO {}").format(
                    role_ident
                )
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Provision & sync PostgreSQL clinic_app role.")
    parser.add_argument(
        "--migration-url",
        default=os.environ.get("MIGRATION_DATABASE_URL") or os.environ.get("DATABASE_URL") or "",
        help="PostgreSQL owner/migration URL",
    )
    parser.add_argument(
        "--app-password",
        default=os.environ.get("CLINIC_APP_PASSWORD", ""),
        help="Runtime password for clinic_app role",
    )
    parser.add_argument(
        "--owner-user",
        default=os.environ.get("POSTGRES_USER", ""),
        help="DDL owner role name (defaults to connection current_user)",
    )
    args = parser.parse_args(argv)
    provision_roles(
        migration_database_url=args.migration_url,
        clinic_app_password=args.app_password,
        owner_user=args.owner_user or None,
    )
    print("OK: clinic_app role provisioned and synchronized")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
