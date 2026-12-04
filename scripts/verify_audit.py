#!/usr/bin/env python3
"""
CLI verifier for the tamper-evident SHA-256 audit log hash-chain.

Usage:
    python scripts/verify_audit.py
    python scripts/verify_audit.py --db-path data_runtime/clinic.db
    python scripts/verify_audit.py --db-url postgresql+psycopg://clinic:clinic@127.0.0.1:5432/clinic
"""
from __future__ import annotations

import argparse
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from app.config import settings  # noqa: E402
from app.services.audit import verify_audit_chain  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Verify tamper-evident audit_log hash chain")
    parser.add_argument("--db-url", default=None, help="Explicit SQLAlchemy database URL")
    parser.add_argument("--db-path", default=None, help="SQLite DB file path override")
    parser.add_argument("--org-id", default=None, help="Verify a specific organization_id only")
    args = parser.parse_args(argv)

    target_url: str | None = args.db_url
    if target_url is None and args.db_path:
        target_url = f"sqlite:///{args.db_path}"
    if target_url is None:
        target_url = settings.effective_database_url

    ok, _count, message = verify_audit_chain(db_url=target_url, organization_id=args.org_id)
    print(message)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
