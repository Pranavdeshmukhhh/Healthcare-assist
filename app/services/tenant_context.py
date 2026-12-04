"""
Request- and worker-scoped tenant context via Python `contextvars`.

Tenant identity (`organization_id`) is derived strictly from authenticated DB user
records / signed JWT claims, or an outbox event's persisted `organization_id` —
never from unverified inbound HTTP headers.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar, Token

DEFAULT_ORG_ID = "clinic_default"
DEFAULT_ORG_NAME = "Default Family Clinic"

_current_org_id: ContextVar[str] = ContextVar("clinic_current_org_id", default=DEFAULT_ORG_ID)


def get_current_org_id() -> str:
    """Return the active organization_id (defaults to `clinic_default` in single-tenant/demo)."""
    return _current_org_id.get()


def set_current_org_id(org_id: str) -> Token[str]:
    """Bind `org_id` to the active execution context and return its reset Token."""
    cleaned = (org_id or "").strip() or DEFAULT_ORG_ID
    return _current_org_id.set(cleaned)


def reset_current_org_id(token: Token[str]) -> None:
    """Restore previous organization_id context from `token`."""
    _current_org_id.reset(token)


@contextmanager
def tenant_scope(org_id: str) -> Iterator[str]:
    """Scoped context manager binding `org_id` and guaranteeing reset on exit."""
    tok = set_current_org_id(org_id)
    try:
        yield get_current_org_id()
    finally:
        reset_current_org_id(tok)
