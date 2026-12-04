"""Health, liveness, readiness, and Prometheus metrics endpoints."""
import logging

from fastapi import APIRouter
from fastapi.responses import JSONResponse, PlainTextResponse
from sqlalchemy import select, text

from app.config import settings
from app.infrastructure.models import OrganizationModel
from app.infrastructure.unit_of_work import UnitOfWork
from app.services.metrics import render_prometheus, set_outbox_pending_events
from app.services.safety import kb_drug_count

log = logging.getLogger("clinic.health")
router = APIRouter(tags=["health"])


@router.get("/health")
async def health() -> dict:
    """
    Return application status and which integrations are configured.
    Responds with booleans only — never exposes API keys or tokens.
    """
    return {
        "status": "ok",
        "demo_mode": settings.DEMO_MODE,
        "integrations": {
            "hindsight": settings.hindsight_configured,
            "groq": settings.groq_configured,
            "telegram": settings.telegram_configured,
        },
    }


@router.get("/livez")
async def livez() -> dict[str, str]:
    """Process liveness probe."""
    return {"status": "alive"}


@router.get("/readyz")
async def readyz():
    """Readiness probe: verify DB connectivity and non-empty drug knowledge base."""
    db_ok = False
    try:
        with UnitOfWork() as uow:
            val = uow.session.scalar(text("SELECT 1"))
            db_ok = val == 1
    except Exception as exc:
        log.warning("Readiness DB check failed: %s", exc)

    kb_count = kb_drug_count()
    kb_ok = kb_count > 0

    payload = {
        "status": "ready" if (db_ok and kb_ok) else "not_ready",
        "checks": {
            "database": db_ok,
            "drug_kb": kb_ok,
            "kb_drugs": kb_count,
        },
    }
    if db_ok and kb_ok:
        return payload
    return JSONResponse(status_code=503, content=payload)


@router.get("/metrics")
async def metrics() -> PlainTextResponse:
    """Prometheus text exposition metrics (refreshes pending outbox gauge per org)."""
    try:
        with UnitOfWork() as uow:
            org_ids = list(
                uow.session.scalars(
                    select(OrganizationModel.id).order_by(OrganizationModel.id.asc())
                ).all()
            )
        total_pending = 0
        for org_id in org_ids:
            with UnitOfWork(organization_id=org_id) as org_uow:
                total_pending += org_uow.outbox.count_pending(all_orgs=False)
        set_outbox_pending_events(total_pending)
    except Exception:
        pass
    return PlainTextResponse(
        content=render_prometheus(),
        media_type="text/plain; version=0.0.4; charset=utf-8",
    )
