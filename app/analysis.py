"""On-demand incident analysis. Only allowlisted telemetry leaves the app."""
import json
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import diagnostics
from .llm import LLMBadOutput, LMStudioClient


class Report(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    severity: Literal["normal", "warning", "critical"]
    summary: str = Field(min_length=1, max_length=600)
    likely_cause: str = Field(min_length=1, max_length=800)
    impact: str = Field(min_length=1, max_length=600)
    evidence: list[str] = Field(min_length=1, max_length=6)
    next_checks: list[str] = Field(min_length=1, max_length=6)


def snapshot():
    captured = datetime.now(timezone.utc).isoformat()
    sessions = diagnostics.list_sessions()
    locks = diagnostics.blocking_report()
    findings = diagnostics.config_checks()["findings"]
    tables = diagnostics.table_health()
    flagged = sorted((s for s in sessions if s["flags"]),
                     key=lambda s: (len(s["blocking"]), s["activity_seconds"]), reverse=True)
    return {
        "captured_at": captured,
        "connections": len(sessions),
        "long_running": sum("long_running" in s["flags"] for s in sessions),
        "idle_in_transaction": sum("idle_in_transaction" in s["flags"] for s in sessions),
        "blocked": locks["blocked_sessions"],
        "root_blockers": [{k: r[k] for k in ("pid", "state", "total_blocked")}
                          for r in locks["root_blockers"][:8]],
        "waiting": [{k: e[k] for k in ("blocked_pid", "blocking_pid", "blocked_seconds",
                                       "waiting_locktype", "waiting_mode")}
                    for e in locks["edges"][:12]],
        "flagged_sessions": [
            {"pid": s["pid"], "state": s["state"], "flags": s["flags"],
             "seconds_in_state_or_query": round(s["activity_seconds"], 2),
             "wait_type": s["wait_event_type"]} for s in flagged[:12]],
        "configuration": [{k: f[k] for k in ("severity", "setting", "title")}
                          for f in findings if f["severity"] != "info"][:10],
        "table_warnings": [{"dead_pct": t["dead_pct"], "notes": t["notes"]}
                           for t in tables if t["notes"]][:5],
    }


def analyze():
    data = snapshot()
    system = (
        "You are a PostgreSQL incident analyst. Use only supplied metrics. Samples are bounded "
        "and collected sequentially. Separate observations from hypotheses. Prioritize actual "
        "blocking chains, then long queries and idle transactions. Configuration warnings alone "
        "do not establish an outage. If evidence is insufficient say so. Cite specific metrics "
        "and PIDs in evidence. Suggest only non-destructive verification steps. Never issue SQL, "
        "commands or instructions to terminate sessions. Return JSON only with severity "
        "(normal, warning or critical), summary, likely_cause, impact (strings), evidence and "
        "next_checks (arrays of 1 to 6 short strings)."
    )
    raw, model = LMStudioClient().chat_json(system, json.dumps(data), Report.model_json_schema())
    try:
        report = Report.model_validate(raw)
    except ValidationError as exc:
        raise LLMBadOutput("Invalid incident report. Retry with a structured-output model.") from exc
    return {"snapshot": data, "model": model, "report": report.model_dump()}
