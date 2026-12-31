"""Executes guarded cancel/terminate actions and keeps the audit log."""
from __future__ import annotations

import json
import logging
import threading
import time
from datetime import datetime, timezone
from typing import Any

from . import diagnostics
from .config import settings
from .db import DatabaseUnavailable, fetch_all, get_conn
from .safety import TerminationRequest, evaluate

log = logging.getLogger("pgdiag.actions")



AUDIT_DDL = """
CREATE TABLE IF NOT EXISTS diag_audit_log (
    id              bigserial PRIMARY KEY,
    at              timestamptz NOT NULL DEFAULT now(),
    operator        text        NOT NULL,
    client_ip       text,
    action          text        NOT NULL,
    dry_run         boolean     NOT NULL,
    target_pid      integer     NOT NULL,
    target_user     text,
    target_database text,
    target_app      text,
    target_query    text,
    reason          text        NOT NULL,
    outcome         text        NOT NULL,
    violations      jsonb       NOT NULL DEFAULT '[]'::jsonb,
    warnings        jsonb       NOT NULL DEFAULT '[]'::jsonb
)
"""

# Fallback when the audit table cannot be written (e.g. read-only role). Never silently drop.
_memory_audit: list[dict[str, Any]] = []
_memory_lock = threading.Lock()
_audit_table_ok = False


def ensure_audit_table() -> None:
    global _audit_table_ok
    try:
        with get_conn() as conn:
            conn.execute(AUDIT_DDL)
        _audit_table_ok = True
    except Exception as exc:  # noqa: BLE001
        log.warning("Audit table unavailable, using in-memory audit log: %s", exc)
        _audit_table_ok = False


def _insert(conn, entry):
    return conn.execute(
        """INSERT INTO diag_audit_log
           (at, operator, client_ip, action, dry_run, target_pid, target_user,
            target_database, target_app, target_query, reason, outcome,
            violations, warnings)
           VALUES (clock_timestamp(), %(operator)s, %(client_ip)s, %(action)s, %(dry_run)s,
                   %(target_pid)s, %(target_user)s, %(target_database)s,
                   %(target_app)s, %(target_query)s, %(reason)s, %(outcome)s,
                   %(violations)s::jsonb, %(warnings)s::jsonb) RETURNING id""",
        {**entry, "violations": json.dumps(entry["violations"]),
         "warnings": json.dumps(entry["warnings"])},
        ).fetchone()["id"]


def _reserve(entry):
    """Serialize the count and durable reservation across workers in this database."""
    with get_conn() as conn, conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL READ COMMITTED")
        conn.execute("SELECT pg_advisory_xact_lock(122471, 3812)")
        used = conn.execute("""
            SELECT count(*) AS n FROM diag_audit_log
            WHERE NOT dry_run AND outcome <> 'refused'
              AND at > clock_timestamp() - interval '60 seconds'
        """).fetchone()["n"]
        if used >= settings.max_terminations_per_minute:
            return None
        return _insert(conn, {**entry, "outcome": "pending: verify outcome"})


def _audit(entry: dict[str, Any]) -> None:
    global _audit_table_ok
    log.info("AUDIT pid=%s outcome=%s", entry["target_pid"], entry["outcome"])
    if not _audit_table_ok:
        ensure_audit_table()
    if _audit_table_ok:
        try:
            with get_conn() as conn:
                _insert(conn, entry)
            return
        except Exception as exc:  # noqa: BLE001
            log.warning("Audit insert failed, keeping entry in memory: %s", exc)
    with _memory_lock:
        _memory_audit.append({**entry, "at": datetime.now(timezone.utc)})


def audit_entries(limit: int = 100) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    try:
        rows = fetch_all("SELECT * FROM diag_audit_log ORDER BY at DESC LIMIT %(n)s",
                             {"n": limit})
    except Exception as exc:
        log.warning("Could not read audit table: %s", exc)
    with _memory_lock:
        rows += [dict(e, id=None) for e in reversed(_memory_audit)]
    rows.sort(key=lambda r: r["at"], reverse=True)
    return rows[:limit]


def _wait_for_effect(pid: int, mode: str, before: dict[str, Any], timeout: float = 3.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        now = diagnostics.get_session(pid)
        if now is None or now.get("backend_start") != before.get("backend_start"):
            return "session ended"
        if mode == "cancel" and (now.get("query_start") != before.get("query_start")
                                 or now.get("state") != before.get("state")):
            return f"statement changed or ended; session now '{now.get('state')}'"
        time.sleep(0.25)
    return "signal sent but the session is still present; check again or escalate to terminate"


def execute(pid: int, req: TerminationRequest, client_ip: str | None) -> dict[str, Any]:
    entry = {
        "operator": req.operator, "client_ip": client_ip, "action": req.mode,
        "dry_run": req.dry_run, "target_pid": pid, "target_user": None,
        "target_database": None, "target_app": None, "target_query": None,
        "reason": req.reason, "violations": [], "warnings": [],
    }
    try:
        session = diagnostics.get_session(pid)
    except Exception:
        _audit({**entry, "outcome": "failed: session lookup"})
        raise
    decision = evaluate(session, req, settings)
    entry.update(target_user=(session or {}).get("username"),
                 target_database=(session or {}).get("database"),
                 target_app=(session or {}).get("application_name"),
                 violations=decision.violations, warnings=decision.warnings)

    result: dict[str, Any] = {
        "pid": pid, "mode": req.mode, "dry_run": req.dry_run,
        "allowed": decision.allowed, "violations": decision.violations,
        "warnings": decision.warnings, "session": session, "executed": False,
    }

    if not decision.allowed:
        entry["outcome"] = "refused"
        _audit(entry)
        result["outcome"] = "refused"
        return result

    if req.dry_run:
        entry["outcome"] = "dry-run: would be allowed"
        _audit(entry)
        result["outcome"] = entry["outcome"]
        return result

    try:
        audit_id = _reserve(entry)
    except Exception as exc:
        _audit({**entry, "outcome": "failed: could not reserve audit record"})
        raise DatabaseUnavailable("Action blocked because the audit log is unavailable.") from exc
    if audit_id is None:
        msg = (f"Rate limit reached: at most {settings.max_terminations_per_minute} "
               "cancel/terminate actions per minute.")
        entry["outcome"] = "refused"
        entry["violations"] = [msg]
        _audit(entry)
        result.update(allowed=False, violations=[msg], outcome="refused")
        return result

    fn = "pg_cancel_backend" if req.mode == "cancel" else "pg_terminate_backend"
    assert session is not None
    outcome = "failed: signal status unknown"
    try:
        with get_conn() as conn:
            row = conn.execute(
                f"SELECT {fn}(pid) AS signalled FROM pg_stat_activity "
                "WHERE pid = %s AND backend_start = %s AND query_start = %s "
                "AND state_change = %s AND state = %s "
                "AND application_name IS NOT DISTINCT FROM %s",
                (pid, req.expected_backend_start, req.expected_query_start,
                 req.expected_state_change, session["state"], session["application_name"]),
            ).fetchone()
        signalled = bool(row and row["signalled"])
        if signalled:
            outcome = "signal sent: verification failed"
            outcome = _wait_for_effect(pid, req.mode, session)
        else:
            outcome = "failed: activity changed, session ended or signal rejected"
        result.update(executed=signalled, allowed=signalled, outcome=outcome)
        return result
    finally:
        try:
            with get_conn() as conn:
                updated = conn.execute("UPDATE diag_audit_log SET outcome = %s WHERE id = %s",
                                       (outcome, audit_id))
                if updated.rowcount != 1:
                    raise RuntimeError("Missing audit reservation")
        except Exception:
            log.exception("Unable to finalize audit id=%s, outcome=%s", audit_id, outcome)
            with _memory_lock:
                _memory_audit.append({**entry, "outcome": outcome, "at": datetime.now(timezone.utc)})
