"""
FastAPI application factory.

Import the `app` object from here:
    uvicorn app.main:app --reload

The root main.py shim also re-exports it so that
    uvicorn main:app
continues to work.
"""
import asyncio
import contextlib
import logging
import pathlib
import re
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.config import settings
from app.db import init_db, seed_demo_users
from app.routers import admin, auth, doctor, health, patient, pharmacy
from app.services.memory import seed_patient_memory
from app.services.metrics import record_request
from app.services.rate_limit import limiter
from app.services.tenant_context import DEFAULT_ORG_ID, tenant_scope
from app.services.tracing import StructuredJsonFormatter, start_request_trace
from app.workers.outbox_worker import OutboxWorker

# ── Structured JSON Logging (with trace_id / request_id / organization_id) ────
logging.basicConfig(level=logging.INFO, format="%(message)s")
log = logging.getLogger("clinic")
for _handler in logging.getLogger().handlers:
    _handler.setFormatter(StructuredJsonFormatter())


# ── Lifespan ─────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI):
    log.info("🔗 HINDSIGHT_BASE_URL = %s", settings.HINDSIGHT_BASE_URL)
    log.info("🔧 DEMO_MODE          = %s", settings.DEMO_MODE)
    log.info("⚡ RATELIMIT_ENABLED  = %s", settings.RATELIMIT_ENABLED)
    log.info(
        "🔌 Integrations       — hindsight=%s | groq=%s | telegram=%s",
        settings.hindsight_configured,
        settings.groq_configured,
        settings.telegram_configured,
    )
    init_db()
    seed_demo_users()          # no-op unless DEMO_MODE=true
    await seed_patient_memory()

    worker: OutboxWorker | None = None
    worker_task: asyncio.Task[None] | None = None
    if settings.OUTBOX_WORKER_ENABLED:
        worker = OutboxWorker(max_retries=settings.OUTBOX_MAX_RETRIES)
        worker_task = asyncio.create_task(worker.run_forever())

    log.info("✅ Clinic backend ready — http://127.0.0.1:8000")
    try:
        yield
    finally:
        if worker is not None and worker_task is not None:
            worker.stop()
            worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker_task


# ── App factory ───────────────────────────────────────────────────────────────
app = FastAPI(
    title="Family Clinic Memory Assistant",
    description=(
        "FastAPI backend connecting a doctor's desk and pharmacy counter "
        "via Hindsight persistent memory."
    ),
    version="0.3.0",
    lifespan=lifespan,
)

# ── Middleware ────────────────────────────────────────────────────────────────
_SAFE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_DOCS_CSP = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
    "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data: https://fastapi.tiangolo.com; "
    "frame-ancestors 'none'"
)
_UI_CSP = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; "
    "font-src 'self' https://fonts.gstatic.com; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "object-src 'none'; "
    "base-uri 'self'; "
    "form-action 'self'; "
    "frame-ancestors 'none'"
)
_API_CSP = "default-src 'none'; frame-ancestors 'none'"


def _csp_for_path(path: str) -> str:
    if path in ("/docs", "/docs/oauth2-redirect", "/redoc"):
        return _DOCS_CSP
    if path in ("/", "/doctor-page", "/pharmacy-page") or path.startswith("/static/"):
        return _UI_CSP
    return _API_CSP


@app.middleware("http")
async def observability_and_security_headers(request: Request, call_next):
    inbound_id = (request.headers.get("X-Request-ID") or "").strip()
    request_id = inbound_id if _SAFE_REQUEST_ID_RE.match(inbound_id) else str(uuid.uuid4())
    request.state.request_id = request_id

    t0 = time.perf_counter()
    with (
        tenant_scope(DEFAULT_ORG_ID),
        start_request_trace(
            request.headers, request_id, span_name=f"{request.method} {request.url.path}"
        ) as (trace_id, traceparent),
    ):
        request.state.trace_id = trace_id
        request.state.traceparent = traceparent
        response = await call_next(request)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    route_obj = request.scope.get("route")
    route_tmpl = getattr(route_obj, "path", "unmatched")
    record_request(request.method, str(route_tmpl), response.status_code, elapsed_ms)

    response.headers["X-Request-ID"] = request_id
    response.headers["X-Trace-ID"] = trace_id
    response.headers["traceparent"] = traceparent
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Content-Security-Policy"] = _csp_for_path(request.url.path)
    return response


app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Rate limiting ─────────────────────────────────────────────────────────────
app.state.limiter = limiter


# ── Exception handlers — generic messages, never stack traces ─────────────────

@app.exception_handler(RateLimitExceeded)
async def _rate_limit_handler(request: Request, exc: RateLimitExceeded) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        content={"detail": "Too many requests. Please slow down and try again."},
    )


@app.exception_handler(StarletteHTTPException)
async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    return JSONResponse(status_code=exc.status_code, content={"detail": exc.detail})


@app.exception_handler(RequestValidationError)
async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": "Invalid request data", "errors": exc.errors()},
    )


@app.exception_handler(Exception)
async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """Catch-all: log with traceback, but return a generic 500 to the client."""
    log.error(
        "Unhandled %s on %s %s",
        type(exc).__name__, request.method, request.url.path,
        exc_info=True,
    )
    return JSONResponse(status_code=500, content={"detail": "Internal server error"})


# ── Routers ───────────────────────────────────────────────────────────────────
app.include_router(health.router)
app.include_router(auth.router)
app.include_router(doctor.router)
app.include_router(pharmacy.router)
app.include_router(patient.router)
app.include_router(admin.router)

# ── Static files & page routes ────────────────────────────────────────────────
STATIC_DIR = pathlib.Path(__file__).parent.parent / "static"
STATIC_DIR.mkdir(exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_frontend():
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/doctor-page")
async def serve_doctor():
    return FileResponse(str(STATIC_DIR / "doctor.html"))


@app.get("/pharmacy-page")
async def serve_pharmacy():
    return FileResponse(str(STATIC_DIR / "pharmacy.html"))
