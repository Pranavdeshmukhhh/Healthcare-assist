"""
Database initialisation, inventory seeding, and backward-compatible helpers.

Primary persistence runs through SQLAlchemy 2.x (`app/infrastructure/`) and
`UnitOfWork`, supporting both PostgreSQL 16 (`DATABASE_URL`) and SQLite WAL mode.
"""
from __future__ import annotations

import datetime
import logging
import sqlite3
from collections.abc import Generator
from contextlib import contextmanager

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from app.config import settings
from app.infrastructure.database import is_postgres, run_migrations
from app.infrastructure.models import OrganizationModel, UserModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.repositories.patient_repository import merge_unique, parse_json_list
from app.services.tenant_context import DEFAULT_ORG_ID, DEFAULT_ORG_NAME

log = logging.getLogger("clinic.db")


@contextmanager
def get_db() -> Generator[sqlite3.Connection, None, None]:
    """Legacy SQLite connection helper retained for SQLite-specific tests."""
    conn = sqlite3.connect(settings.DB_PATH, timeout=30.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=30000;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
    finally:
        conn.close()


# ── Inventory seed data ──────────────────────────────────────────────────────
CORE_MEDS: list[tuple[str, int, int]] = [
    # (medicine_name, quantity, reorder_threshold)
    ("Metformin 500mg",      40, 15),
    ("Lisinopril 5mg",        6,  5),
    ("Amlodipine 5mg",       25, 10),
    ("Azithromycin 500mg",   18,  8),
    ("Amoxicillin 500mg",     0, 10),   # intentionally out of stock (demo)
    ("Paracetamol 500mg",    60, 20),
    ("Atorvastatin 10mg",    12,  6),
    ("Omeprazole 20mg",      30, 10),
    ("Paracetamol 650mg",    35, 12),
    ("Ibuprofen 400mg",      48, 12),
    ("Ibuprofen 600mg",      22, 10),
    ("Aspirin 75mg",         55, 15),
    ("Aspirin 325mg",        28,  8),
    ("Diclofenac 50mg",      20,  7),
    ("Naproxen 250mg",       14,  6),
    ("Nimesulide 100mg",     17,  5),
    ("Mefenamic Acid 250mg", 11,  4),
    ("Tramadol 50mg",        10,  4),
    ("Ketorolac 10mg",        7,  3),
    ("Metamizole 500mg",     13,  5),
    ("Dexamethasone 4mg",    16,  5),
    ("Methylprednisolone 4mg", 9, 4),
    ("Cetirizine 10mg",      45, 12),
    ("Loratadine 10mg",      38, 10),
    ("Fexofenadine 120mg",   21,  7),
    ("Levocetirizine 5mg",   33,  9),
    ("Chlorpheniramine 4mg", 40, 10),
    ("Dextromethorphan 15mg",24,  7),
    ("Guaifenesin 100mg",    31,  8),
    ("Ambroxol 30mg",        42, 10),
    ("Bromhexine 8mg",       36,  9),
    ("Salbutamol 4mg",       19,  7),
    ("Montelukast 10mg",     16,  6),
    ("Diphenhydramine 25mg", 22,  7),
    ("Pseudoephedrine 60mg", 11,  5),
    ("Budesonide 200mcg",     8,  4),
    ("Ipratropium 20mcg",     5,  3),
    ("Amoxicillin 250mg",    22,  8),
    ("Amoxicillin+Clavulanate 625mg", 14, 6),
    ("Ciprofloxacin 500mg",  17,  6),
    ("Doxycycline 100mg",    13,  5),
    ("Metronidazole 400mg",  26,  8),
    ("Cefixime 200mg",       11,  5),
    ("Cephalexin 500mg",     10,  5),
    ("Co-trimoxazole 480mg",  8,  4),
    ("Erythromycin 500mg",    9,  4),
    ("Clindamycin 300mg",     7,  3),
    ("Levofloxacin 500mg",   12,  5),
    ("Nitrofurantoin 100mg",  6,  3),
    ("Clarithromycin 500mg",  5,  3),
    ("Metformin 1000mg",     28,  8),
    ("Glibenclamide 5mg",    19,  7),
    ("Glipizide 5mg",        15,  6),
    ("Sitagliptin 50mg",     11,  5),
    ("Voglibose 0.2mg",       8,  4),
    ("Insulin Regular 100IU/ml", 7, 3),
    ("Insulin NPH 100IU/ml",  5,  2),
    ("Empagliflozin 10mg",    9,  3),
    ("Dapagliflozin 10mg",    6,  3),
    ("Lisinopril 10mg",      15,  5),
    ("Amlodipine 10mg",      18,  6),
    ("Atenolol 25mg",        24,  7),
    ("Atenolol 50mg",        14,  5),
    ("Enalapril 5mg",        12,  5),
    ("Losartan 50mg",        18,  6),
    ("Telmisartan 40mg",     11,  5),
    ("Hydrochlorothiazide 25mg", 14, 5),
    ("Furosemide 40mg",       9,  4),
    ("Spironolactone 25mg",   7,  3),
    ("Bisoprolol 5mg",       13,  5),
    ("Pantoprazole 40mg",    32, 10),
    ("Ranitidine 150mg",     20,  7),
    ("Domperidone 10mg",     27,  8),
    ("Ondansetron 4mg",      16,  6),
    ("Metoclopramide 10mg",  13,  5),
    ("Loperamide 2mg",       18,  6),
    ("ORS Powder",           50, 15),
    ("Zinc 20mg",            30, 10),
    ("Lactulose 10g",         9,  4),
    ("Vitamin C 500mg",      65, 15),
    ("Vitamin D3 60000IU",   22,  7),
    ("Vitamin B12 500mcg",   29,  8),
    ("Iron 100mg",           24,  8),
    ("Calcium 500mg",        28,  8),
    ("Folic Acid 5mg",       20,  7),
    ("Multivitamin Tablet",  38, 10),
    ("Levothyroxine 25mcg",  13,  5),
    ("Levothyroxine 50mcg",  11,  5),
    ("Levothyroxine 100mcg",  7,  3),
    ("Prednisolone 5mg",     16,  5),
    ("Hydrocortisone 20mg",   6,  3),
    ("Atorvastatin 20mg",    19,  7),
    ("Rosuvastatin 10mg",    16,  6),
    ("Alprazolam 0.25mg",     6,  3),
    ("Sertraline 50mg",       9,  4),
    ("Hydrocortisone Cream 1%",  10, 4),
    ("Clotrimazole Cream 1%",     8, 3),
    ("Mupirocin Ointment 2%",     6, 3),
    ("Betamethasone Cream 0.1%",  5, 2),
]


def ensure_organization(
    org_id: str = DEFAULT_ORG_ID,
    name: str = DEFAULT_ORG_NAME,
) -> None:
    """Idempotently ensure an organization row exists in `organizations`."""
    now = datetime.datetime.now(datetime.UTC).isoformat()
    with UnitOfWork(immediate_write=True, organization_id=org_id) as uow:
        vals = {"id": org_id, "name": name, "created_at": now}
        if is_postgres(uow.session):
            uow.session.execute(
                pg_insert(OrganizationModel)
                .values(**vals)
                .on_conflict_do_nothing(index_elements=[OrganizationModel.id])
            )
        else:
            uow.session.execute(
                sqlite_insert(OrganizationModel)
                .values(**vals)
                .on_conflict_do_nothing(index_elements=[OrganizationModel.id])
            )
        uow.commit()


def init_db() -> None:
    """Apply Alembic migrations (`head`) and idempotently seed default organization & inventory."""
    run_migrations()
    ensure_organization(DEFAULT_ORG_ID, DEFAULT_ORG_NAME)
    with UnitOfWork(immediate_write=True, organization_id=DEFAULT_ORG_ID) as uow:
        uow.inventory.seed_if_missing(CORE_MEDS)
        uow.commit()
    log.info("📦 DB initialised via Alembic — %d core medicines ensured", len(CORE_MEDS))


def seed_demo_users() -> None:
    """Seed three demo users only when DEMO_MODE=true (idempotent)."""
    if not settings.DEMO_MODE:
        return

    from app.services.auth import hash_password  # local import avoids circular dep at startup

    ensure_organization(DEFAULT_ORG_ID, DEFAULT_ORG_NAME)
    demo_accounts = [
        ("doctor_demo",     "demo1234", "doctor"),
        ("pharmacist_demo", "demo1234", "pharmacist"),
        ("owner_demo",      "demo1234", "owner"),
    ]

    with UnitOfWork(immediate_write=True, organization_id=DEFAULT_ORG_ID) as uow:
        for username, password, role in demo_accounts:
            existing = uow.session.get(UserModel, username)
            if existing is not None:
                continue
            vals = {
                "username": username,
                "organization_id": DEFAULT_ORG_ID,
                "password_hash": hash_password(password),
                "role": role,
            }
            if is_postgres(uow.session):
                uow.session.execute(
                    pg_insert(UserModel)
                    .values(**vals)
                    .on_conflict_do_nothing(index_elements=[UserModel.username])
                )
            else:
                uow.session.execute(
                    sqlite_insert(UserModel)
                    .values(**vals)
                    .on_conflict_do_nothing(index_elements=[UserModel.username])
                )
            log.info("👤 Demo user seeded: %s (%s)", username, role)
        uow.commit()


# ── Convenience profile & idempotency wrappers ────────────────────────────────

def get_patient_profile(
    patient_id: str,
    organization_id: str | None = None,
) -> tuple[list[str], list[str]]:
    with UnitOfWork(organization_id=organization_id) as uow:
        return uow.patients.get_profile(patient_id)


def upsert_patient_profile(
    patient_id: str,
    allergies: list[str],
    current_meds: list[str],
    organization_id: str | None = None,
) -> tuple[list[str], list[str]]:
    with UnitOfWork(immediate_write=True, organization_id=organization_id) as uow:
        merged = uow.patients.upsert_profile(patient_id, allergies, current_meds)
        uow.commit()
        return merged


def is_seed_key_done(seed_key: str) -> bool:
    with UnitOfWork() as uow:
        return uow.patients.is_seed_key_done(seed_key)


def mark_seed_key_done(seed_key: str) -> None:
    with UnitOfWork(immediate_write=True) as uow:
        uow.patients.mark_seed_key_done(seed_key)
        uow.commit()


__all__ = [
    "CORE_MEDS",
    "get_db",
    "get_patient_profile",
    "init_db",
    "is_seed_key_done",
    "mark_seed_key_done",
    "merge_unique",
    "parse_json_list",
    "seed_demo_users",
    "upsert_patient_profile",
]
