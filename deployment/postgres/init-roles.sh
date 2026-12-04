#!/bin/sh
set -eu

# Dynamic least-privilege PostgreSQL runtime role provisioning.
# Syncs `clinic_app` password from CLINIC_APP_PASSWORD and binds default privileges
# to OWNER_USER cleanly via format('%I').
APP_PW="${CLINIC_APP_PASSWORD:-}"
if [ -z "$APP_PW" ]; then
    echo "ERROR: CLINIC_APP_PASSWORD must be set before initializing PostgreSQL roles." >&2
    exit 1
fi

OWNER_USER="${POSTGRES_USER:-clinic}"
TARGET_DB="${POSTGRES_DB:-clinic}"

psql -v ON_ERROR_STOP=1 --username "$OWNER_USER" --dbname "$TARGET_DB" \
    -v app_pw="$APP_PW" -v owner_user="$OWNER_USER" <<'EOSQL'
SELECT set_config('app.owner_user', :'owner_user', false);

DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'clinic_app') THEN
        CREATE ROLE clinic_app
            LOGIN
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOBYPASSRLS;
    ELSE
        ALTER ROLE clinic_app
            LOGIN
            NOSUPERUSER
            NOCREATEDB
            NOCREATEROLE
            NOBYPASSRLS;
    END IF;
END
$$;

ALTER ROLE clinic_app WITH PASSWORD :'app_pw';

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
REVOKE CREATE ON SCHEMA public FROM clinic_app;
GRANT USAGE ON SCHEMA public TO clinic_app;

GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO clinic_app;
GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO clinic_app;

DO $$
DECLARE
    v_owner text := current_setting('app.owner_user');
BEGIN
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO clinic_app',
        v_owner
    );
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public GRANT USAGE, SELECT ON SEQUENCES TO clinic_app',
        v_owner
    );
END
$$;

DO $$
BEGIN
    IF to_regclass('public.alembic_version') IS NOT NULL THEN
        REVOKE INSERT, UPDATE, DELETE, TRUNCATE ON TABLE alembic_version FROM clinic_app;
        GRANT SELECT ON TABLE alembic_version TO clinic_app;
    END IF;
END
$$;
EOSQL
