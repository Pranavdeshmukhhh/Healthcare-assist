"""POST /auth/login — issue a signed PyJWT scoped to the authenticated user's organization."""
import logging

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import text

from app.infrastructure.database import is_postgres
from app.infrastructure.models import UserModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.services.audit import append_audit
from app.services.auth import create_access_token, verify_password
from app.services.rate_limit import rate_limit
from app.services.tenant_context import DEFAULT_ORG_ID

log = logging.getLogger("clinic.auth_router")
router = APIRouter(prefix="/auth", tags=["auth"])


class LoginRequest(BaseModel):
    username: str
    password: str


@router.post("/login")
@rate_limit("10/minute")
async def login(request: Request, body: LoginRequest):
    """
    Authenticate with username + password; return a Bearer JWT carrying `org_id`.
    Tenant identity is looked up strictly from the user's DB record, never headers.
    """
    with UnitOfWork() as uow:
        if is_postgres(uow.session):
            auth_row = uow.session.execute(
                text(
                    "SELECT username, organization_id, password_hash, role "
                    "FROM auth_lookup_user(:username)"
                ),
                {"username": body.username},
            ).mappings().first()
            username = str(auth_row["username"]) if auth_row else None
            password_hash = str(auth_row["password_hash"]) if auth_row else None
            role = str(auth_row["role"]) if auth_row else None
            org_id = str(auth_row["organization_id"]) if auth_row else DEFAULT_ORG_ID
        else:
            row = uow.session.get(UserModel, body.username)
            username = row.username if row else None
            password_hash = row.password_hash if row else None
            role = row.role if row else None
            org_id = row.organization_id if row else DEFAULT_ORG_ID

    _DUMMY_HASH = "$2b$12$KIXtWm6PpqiTPe8EcOH2BudXdTCTDYWJXLJKfnJLpIgYLGWRjRDRm"
    candidate_hash = password_hash or _DUMMY_HASH

    if not username or not role or not verify_password(body.password, candidate_hash):
        append_audit(
            actor=body.username,
            role="unknown",
            action="login_failed",
            entity="user",
            entity_id=body.username,
            details={"ip": request.client.host if request.client else "unknown"},
            organization_id=org_id,
        )
        raise HTTPException(status_code=401, detail="Invalid username or password")

    token = create_access_token(username=username, role=role, organization_id=org_id)

    append_audit(
        actor=username,
        role=role,
        action="login",
        entity="user",
        entity_id=username,
        details={"ip": request.client.host if request.client else "unknown"},
        organization_id=org_id,
    )
    log.info("🔐 LOGIN │ user=%s │ role=%s │ org=%s", username, role, org_id)
    return {"access_token": token, "token_type": "bearer"}
