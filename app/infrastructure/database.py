"""SQLAlchemy 2.x engine management for PostgreSQL (pooled) & SQLite (WAL/NullPool)."""
from __future__ import annotations

import logging
import pathlib
import threading
from typing import Any

from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from app.config import settings
from app.infrastructure.models import Base

log = logging.getLogger("clinic.database")

_ENGINES: dict[str, Engine] = {}
_ENGINE_LOCK = threading.Lock()
_MIGRATION_LOCK = threading.Lock()
_PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[2]


def _configure_sqlite_pragmas(dbapi_connection: Any, _connection_record: Any) -> None:
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL;")
    cursor.execute("PRAGMA busy_timeout=30000;")
    cursor.execute("PRAGMA foreign_keys=ON;")
    cursor.close()


def get_engine(url: str | None = None) -> Engine:
    """Return a cached SQLAlchemy Engine for the active or specified database URL."""
    target_url = url or settings.effective_database_url
    with _ENGINE_LOCK:
        engine = _ENGINES.get(target_url)
        if engine is not None:
            return engine

        if target_url.startswith("sqlite"):
            engine = create_engine(
                target_url,
                connect_args={"check_same_thread": False, "timeout": 30.0},
                poolclass=NullPool,
                future=True,
            )
            event.listen(engine, "connect", _configure_sqlite_pragmas)
        else:
            engine = create_engine(
                target_url,
                pool_pre_ping=True,
                pool_size=15,
                max_overflow=30,
                future=True,
            )

        _ENGINES[target_url] = engine
        return engine


def dispose_all_engines() -> None:
    """Dispose all cached engines (useful in tests when DB_PATH changes)."""
    with _ENGINE_LOCK:
        for eng in _ENGINES.values():
            eng.dispose()
        _ENGINES.clear()


def is_postgres(session: Session) -> bool:
    """True when the bound SQLAlchemy dialect is PostgreSQL."""
    bind = session.get_bind()
    return bind.dialect.name == "postgresql"


def run_migrations(url: str | None = None) -> None:
    """
    Apply Alembic migrations to `head` so Alembic is the single schema source of truth.
    If no `MIGRATION_DATABASE_URL` / explicit `url` is supplied and the DB is already at `head`
    (e.g., restricted `clinic_app` startup after the `migrate` job ran), skip DDL safely.
    """
    with _MIGRATION_LOCK:
        cfg = AlembicConfig(str(_PROJECT_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(_PROJECT_ROOT / "migrations"))
        cfg.attributes["skip_logging_config"] = True

        if url is None and not settings.MIGRATION_DATABASE_URL.strip():
            runtime_engine = get_engine()
            head_rev = ScriptDirectory.from_config(cfg).get_current_head()
            with runtime_engine.connect() as conn:
                current_rev = MigrationContext.configure(conn).get_current_revision()
            if head_rev is not None and current_rev == head_rev:
                log.info("📦 Database already at Alembic head (%s) — skipping DDL", head_rev)
                return

        migration_url = url or settings.effective_migration_database_url
        engine = get_engine(migration_url)
        with engine.begin() as conn:
            cfg.attributes["connection"] = conn
            alembic_command.upgrade(cfg, "head")


def create_schema_for_ephemeral_test(engine: Engine) -> None:
    """Strictly for isolated ephemeral in-memory unit tests; never call in app startup."""
    Base.metadata.create_all(engine)
