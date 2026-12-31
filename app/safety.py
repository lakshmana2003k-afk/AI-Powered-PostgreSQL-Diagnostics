"""Guarded session actions. Authentication is enforced by FastAPI."""
from __future__ import annotations

import hmac
from typing import Any, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from .config import Settings


class TerminationRequest(BaseModel):
    mode: Literal["cancel", "terminate"] = "cancel"
    reason: str = Field(min_length=10, max_length=500,
                        description="Why this session must be stopped (audit log).")
    operator: str = Field(min_length=2, max_length=100, description="Who is doing this.")
    model_config = ConfigDict(str_strip_whitespace=True)
    expected_backend_start: AwareDatetime
    expected_query_start: AwareDatetime
    expected_state_change: AwareDatetime
    dry_run: bool = False


class SafetyDecision(BaseModel):
    allowed: bool
    violations: list[str]
    warnings: list[str]


def check_api_key(settings: Settings, provided: str | None) -> bool:
    if not settings.admin_api_key or not provided:
        return False
    return hmac.compare_digest(settings.admin_api_key.encode(), provided.encode())


def evaluate(session: dict[str, Any] | None, req: TerminationRequest,
             settings: Settings) -> SafetyDecision:
    """Pure policy check. `session` is a row from diagnostics.get_session()."""
    violations: list[str] = []
    warnings: list[str] = []

    if settings.read_only:
        violations.append("Platform is in READ_ONLY mode: cancel/terminate is disabled.")
    if not settings.admin_api_key:
        violations.append("ADMIN_API_KEY is not configured: cancel/terminate is disabled.")

    if session is None:
        violations.append("No backend with that PID exists (it may have already finished).")
        return SafetyDecision(allowed=False, violations=violations, warnings=warnings)

    if session.get("is_self") or session.get("application_name") == settings.app_name:
        violations.append("Refusing to kill one of the diagnostics platform's own connections.")
    if session.get("backend_type") != "client backend":
        violations.append(
            f"Only client backends can be killed (this is a '{session.get('backend_type')}').")
    if session.get("username") in settings.protected_users:
        violations.append(f"Role '{session.get('username')}' is protected (PROTECTED_USERS).")
    app = (session.get("application_name") or "").lower()
    for protected in settings.protected_applications:
        if protected and app.startswith(protected.lower()):
            violations.append(
                f"Application '{session.get('application_name')}' is protected "
                "(PROTECTED_APPLICATIONS).")
            break
    if session.get("database") in settings.protected_databases:
        violations.append(f"Database '{session.get('database')}' is protected (PROTECTED_DATABASES).")
    if session.get("is_superuser") and not settings.allow_superuser_termination:
        violations.append("Target is a superuser session (ALLOW_SUPERUSER_TERMINATION=false).")

    if session.get("backend_start") != req.expected_backend_start:
        violations.append("PID was reused or backend start is unavailable. Refresh and try again.")
    if (session.get("query_start") != req.expected_query_start or
            session.get("state_change") != req.expected_state_change):
        violations.append("Session activity changed. Inspect the current statement again.")

    age = max(0.0, session.get("activity_seconds") or 0.0)
    if age < settings.min_terminate_age_seconds:
        violations.append(
            f"Session has only been in state '{session.get('state')}' for {age:.1f}s "
            f"(minimum {settings.min_terminate_age_seconds}s). Let it finish or wait.")

    state = session.get("state") or ""
    if req.mode == "cancel" and state != "active":
        violations.append("Only active statements can be cancelled. Idle transactions retain locks.")
    if req.mode == "terminate" and session.get("xact_start") is not None:
        warnings.append("Terminating rolls back the session's open transaction.")
    if session.get("blocking"):
        warnings.append(f"This session is blocking {len(session['blocking'])} other session(s).")

    return SafetyDecision(allowed=not violations, violations=violations, warnings=warnings)
