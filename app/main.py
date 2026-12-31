"""FastAPI application: REST API + static dashboard."""
from __future__ import annotations

import logging
import threading
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.security import APIKeyHeader

from . import actions, analysis, diagnostics
from .config import settings
from .db import DatabaseUnavailable, close_pool, fetch_one, init_pool, redacted_url
from .llm import LLMBadOutput, LLMUnavailable, LMStudioClient
from .safety import TerminationRequest, check_api_key

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("pgdiag")

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(_: FastAPI):
    init_pool()
    # Don't hold up startup if PostgreSQL is still coming up; the audit log retries on first use.
    threading.Thread(target=actions.ensure_audit_table, daemon=True).start()
    yield
    close_pool()


def authenticate(key: str | None = Depends(APIKeyHeader(name="X-Admin-Key", auto_error=False))):
    if not settings.admin_api_key:
        raise HTTPException(403, "Set a private ADMIN_API_KEY in .env and restart the server.")
    if not check_api_key(settings, key):
        raise HTTPException(401, "Set a valid API key in Operator to access diagnostics.")


api = APIRouter(dependencies=[Depends(authenticate)])
app = FastAPI(
    title="PostgreSQL Production Diagnostics",
    version="1.0.0",
    description="Find long-running queries, blocked sessions, lock contention and configuration "
                "issues; cancel/terminate sessions behind safety controls; analyze incidents with a local LLM (LM Studio).",
    lifespan=lifespan,
)


@app.exception_handler(DatabaseUnavailable)
async def _db_down(_: Request, exc: DatabaseUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={
        "detail": f"PostgreSQL is unavailable ({redacted_url()}): {exc}"})


@app.exception_handler(LLMUnavailable)
async def _llm_down(_: Request, exc: LLMUnavailable) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(LLMBadOutput)
async def _llm_bad(_: Request, exc: LLMBadOutput) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


# --------------------------------------------------------------------------- health


@api.get("/api/health", tags=["platform"])
def health() -> dict[str, Any]:
    db: dict[str, Any]
    try:
        row = fetch_one("SELECT current_setting('server_version') AS version")
        db = {"ok": True, "version": row["version"] if row else None}
    except Exception as exc:  # noqa: BLE001
        db = {"ok": False, "error": str(exc), "url": redacted_url()}
    return {
        "app": "ok",
        "database": db,
        "llm": LMStudioClient().status(),
        "safety": {
            "read_only": settings.read_only,
            "termination_enabled": settings.termination_enabled,
            "min_terminate_age_seconds": settings.min_terminate_age_seconds,
            "protected_users": settings.protected_users,
            "protected_applications": settings.protected_applications,
            "protected_databases": settings.protected_databases,
            "allow_superuser_termination": settings.allow_superuser_termination,
            "max_terminations_per_minute": settings.max_terminations_per_minute,
        },
    }


# --------------------------------------------------------------------------- diagnostics


@api.get("/api/overview", tags=["diagnostics"])
def get_overview() -> dict[str, Any]:
    return diagnostics.overview()


@api.get("/api/sessions", tags=["diagnostics"])
def get_sessions(include_idle: bool = True, include_system: bool = False) -> list[dict[str, Any]]:
    return diagnostics.list_sessions(include_idle=include_idle, include_system=include_system)


@api.get("/api/sessions/long-running", tags=["diagnostics"])
def get_long_running(min_seconds: int | None = Query(default=None, ge=0)) -> list[dict[str, Any]]:
    return diagnostics.long_running(min_seconds)


@api.get("/api/sessions/idle-in-transaction", tags=["diagnostics"])
def get_idle_in_tx(min_seconds: int | None = Query(default=None, ge=0)) -> list[dict[str, Any]]:
    return diagnostics.idle_in_transaction(min_seconds)


@api.get("/api/sessions/{pid}", tags=["diagnostics"])
def get_session(pid: int) -> dict[str, Any]:
    s = diagnostics.get_session(pid)
    if s is None:
        raise HTTPException(404, f"No backend with pid {pid}")
    return s


@api.get("/api/locks/blocking", tags=["diagnostics"])
def get_blocking() -> dict[str, Any]:
    return diagnostics.blocking_report()


@api.get("/api/locks/contention", tags=["diagnostics"])
def get_lock_contention() -> list[dict[str, Any]]:
    return diagnostics.lock_contention()


@api.get("/api/config/checks", tags=["diagnostics"])
def get_config_checks() -> dict[str, Any]:
    return diagnostics.config_checks()


@api.get("/api/tables/health", tags=["diagnostics"])
def get_table_health() -> list[dict[str, Any]]:
    return diagnostics.table_health()


# --------------------------------------------------------------------------- guarded actions


@api.post("/api/sessions/{pid}/terminate", tags=["actions"])
def terminate_session(pid: int, body: TerminationRequest, request: Request) -> JSONResponse:
    """Validate the inspected activity before signalling the session."""
    client_ip = request.client.host if request.client else None
    result = actions.execute(pid, body, client_ip)
    status = 200 if result["allowed"] else 409
    return JSONResponse(status_code=status, content=_jsonable(result))


@api.get("/api/audit", tags=["actions"])
def get_audit(limit: int = Query(default=100, ge=1, le=1000)) -> list[dict[str, Any]]:
    return actions.audit_entries(limit)


@api.get("/api/llm/status", tags=["diagnostics"])
def llm_status() -> dict[str, Any]:
    return LMStudioClient().status()


@api.post("/api/diagnostics/analyze", tags=["diagnostics"])
def analyze_incident() -> dict[str, Any]:
    return analysis.analyze()


# --------------------------------------------------------------------------- UI


def _jsonable(value: Any) -> Any:
    from fastapi.encoders import jsonable_encoder
    return jsonable_encoder(value)


app.include_router(api)


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
