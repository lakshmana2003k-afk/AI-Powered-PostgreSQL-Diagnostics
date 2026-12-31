"""PostgreSQL diagnostics: sessions, long-running queries, blocking, locks, config, tables."""
from __future__ import annotations

from collections import defaultdict
from typing import Any

from .config import settings
from .db import fetch_all, fetch_one

QUERY_PREVIEW_CHARS = 2000

# --------------------------------------------------------------------------- sessions

SESSIONS_SQL = """
SELECT a.pid,
       a.usename                                   AS username,
       a.datname                                   AS database,
       a.application_name,
       a.client_addr::text                         AS client_addr,
       a.backend_type,
       a.state,
       a.wait_event_type,
       a.wait_event,
       a.backend_start,
       a.xact_start,
       a.query_start,
       a.state_change,
       EXTRACT(EPOCH FROM (now() - a.query_start))::float  AS query_seconds,
       EXTRACT(EPOCH FROM (now() - a.xact_start))::float   AS xact_seconds,
       EXTRACT(EPOCH FROM (now() - a.state_change))::float AS state_seconds,
       pg_blocking_pids(a.pid)                     AS blocked_by,
       left(a.query, %(qmax)s)                     AS query,
       COALESCE(r.rolsuper, false)                 AS is_superuser,
       a.pid = pg_backend_pid()                    AS is_self
FROM pg_stat_activity a
LEFT JOIN pg_roles r ON r.oid = a.usesysid
WHERE (%(include_system)s OR a.backend_type = 'client backend')
ORDER BY a.query_start NULLS LAST
"""


def _activity_seconds(s: dict[str, Any]) -> float:
    """How long the session has been in its current situation."""
    if s.get("state") == "active":
        return s.get("query_seconds") or 0.0
    return s.get("state_seconds") or 0.0


def list_sessions(include_idle: bool = True, include_system: bool = False,
                  include_self: bool = False) -> list[dict[str, Any]]:
    rows = fetch_all(SESSIONS_SQL, {"qmax": QUERY_PREVIEW_CHARS, "include_system": include_system})

    blocks: dict[int, list[int]] = defaultdict(list)
    for r in rows:
        for blocker in r["blocked_by"] or []:
            blocks[blocker].append(r["pid"])

    out = []
    for r in rows:
        r["is_diagnostics"] = r["is_self"] or r["application_name"] == settings.app_name
        if r["is_diagnostics"] and not include_self:
            continue
        if not include_idle and r["state"] == "idle":
            continue
        r["blocking"] = blocks.get(r["pid"], [])
        r["activity_seconds"] = _activity_seconds(r)
        flags = []
        if r["state"] == "active" and (r["query_seconds"] or 0) >= settings.long_query_seconds:
            flags.append("long_running")
        if (r["state"] or "").startswith("idle in transaction") and \
                (r["state_seconds"] or 0) >= settings.idle_in_tx_seconds:
            flags.append("idle_in_transaction")
        if r["blocked_by"]:
            flags.append("blocked")
        if r["blocking"]:
            flags.append("blocker")
        r["flags"] = flags
        out.append(r)
    return out


def get_session(pid: int) -> dict[str, Any] | None:
    for s in list_sessions(include_idle=True, include_system=True, include_self=True):
        if s["pid"] == pid:
            return s
    return None


def long_running(min_seconds: int | None = None) -> list[dict[str, Any]]:
    threshold = settings.long_query_seconds if min_seconds is None else min_seconds
    rows = [
        s for s in list_sessions(include_idle=False)
        if s["state"] == "active" and (s["query_seconds"] or 0) >= threshold
    ]
    return sorted(rows, key=lambda s: s["query_seconds"] or 0, reverse=True)


def idle_in_transaction(min_seconds: int | None = None) -> list[dict[str, Any]]:
    threshold = settings.idle_in_tx_seconds if min_seconds is None else min_seconds
    rows = [
        s for s in list_sessions(include_idle=False)
        if (s["state"] or "").startswith("idle in transaction")
        and (s["state_seconds"] or 0) >= threshold
    ]
    return sorted(rows, key=lambda s: s["state_seconds"] or 0, reverse=True)


# --------------------------------------------------------------------------- blocking & locks

BLOCKING_SQL = """
SELECT blocked.pid                                              AS blocked_pid,
       blocked.usename                                          AS blocked_user,
       blocked.application_name                                 AS blocked_application,
       left(blocked.query, %(qmax)s)                            AS blocked_query,
       EXTRACT(EPOCH FROM (clock_timestamp() - wl.waitstart))::float AS blocked_seconds,
       blocked.wait_event_type,
       blocked.wait_event,
       blocker.pid                                              AS blocking_pid,
       blocker.usename                                          AS blocking_user,
       blocker.application_name                                 AS blocking_application,
       blocker.state                                            AS blocking_state,
       left(blocker.query, %(qmax)s)                            AS blocking_query,
       EXTRACT(EPOCH FROM (now() - blocker.xact_start))::float  AS blocking_xact_seconds,
       wl.locktype                                              AS waiting_locktype,
       wl.mode                                                  AS waiting_mode,
       wl.relation                                              AS waiting_relation
FROM pg_stat_activity blocked
JOIN LATERAL unnest(pg_blocking_pids(blocked.pid)) AS b(pid) ON true
JOIN pg_stat_activity blocker ON blocker.pid = b.pid
LEFT JOIN LATERAL (
    SELECT l.waitstart, l.locktype, l.mode, c.relname::text AS relation
    FROM pg_locks l
    LEFT JOIN pg_class c ON c.oid = l.relation
    WHERE l.pid = blocked.pid AND NOT l.granted
    LIMIT 1
) wl ON true
ORDER BY blocked_seconds DESC NULLS LAST
"""


def blocking_report() -> dict[str, Any]:
    edges = fetch_all(BLOCKING_SQL, {"qmax": QUERY_PREVIEW_CHARS})

    children: dict[int, set[int]] = defaultdict(set)
    blocked_pids: set[int] = set()
    info: dict[int, dict[str, Any]] = {}
    for e in edges:
        children[e["blocking_pid"]].add(e["blocked_pid"])
        blocked_pids.add(e["blocked_pid"])
        info.setdefault(e["blocking_pid"], {
            "pid": e["blocking_pid"],
            "username": e["blocking_user"],
            "application_name": e["blocking_application"],
            "state": e["blocking_state"],
            "query": e["blocking_query"],
            "xact_seconds": e["blocking_xact_seconds"],
        })

    def descendants(pid: int, seen: set[int]) -> set[int]:
        for child in children.get(pid, ()):
            if child not in seen:
                seen.add(child)
                descendants(child, seen)
        return seen

    roots = []
    for pid, meta in info.items():
        if pid in blocked_pids:
            continue  # it is itself waiting: not the root cause
        affected = descendants(pid, set())
        roots.append({
            **meta,
            "directly_blocking": sorted(children[pid]),
            "total_blocked": len(affected),
            "recommendation": _root_recommendation(meta),
        })
    roots.sort(key=lambda r: r["total_blocked"], reverse=True)
    return {"edges": edges, "root_blockers": roots, "blocked_sessions": len(blocked_pids)}


def _root_recommendation(meta: dict[str, Any]) -> str:
    state = meta.get("state") or ""
    if state.startswith("idle in transaction"):
        return ("Session is idle inside an open transaction and holding locks. Cancelling will not "
                "help; terminate it (its transaction rolls back) and fix the client that forgot to "
                "COMMIT. Consider idle_in_transaction_session_timeout.")
    if state == "active":
        return ("Session is actively running. Try 'cancel' first (pg_cancel_backend) so only the "
                "statement is aborted; terminate only if cancel does not release the locks.")
    return "Investigate the session before acting; check the application that owns it."


LOCK_CONTENTION_SQL = """
SELECT COALESCE(c.relname::text, l.locktype)       AS target,
       l.locktype,
       l.mode,
       count(*) FILTER (WHERE l.granted)            AS granted,
       count(*) FILTER (WHERE NOT l.granted)        AS waiting,
       array_agg(DISTINCT l.pid) FILTER (WHERE NOT l.granted) AS waiting_pids
FROM pg_locks l
LEFT JOIN pg_class c ON c.oid = l.relation
WHERE l.pid IS DISTINCT FROM pg_backend_pid()
  AND l.locktype <> 'virtualxid'
  AND (c.relname IS NULL OR c.relname NOT LIKE 'pg\\_%%')
GROUP BY 1, 2, 3
ORDER BY waiting DESC, granted DESC
LIMIT 100
"""


def lock_contention() -> list[dict[str, Any]]:
    return fetch_all(LOCK_CONTENTION_SQL)


# --------------------------------------------------------------------------- overview

OVERVIEW_SQL = """
SELECT split_part(version(), ',', 1)                                 AS version,
       current_setting('server_version_num')::int                     AS version_num,
       current_database()                                             AS database,
       current_user                                                   AS connected_as,
       pg_postmaster_start_time()                                     AS started_at,
       EXTRACT(EPOCH FROM (now() - pg_postmaster_start_time()))::float AS uptime_seconds,
       pg_database_size(current_database())                           AS db_size_bytes,
       current_setting('max_connections')::int                        AS max_connections,
       (SELECT count(*) FROM pg_stat_activity)::int                   AS total_backends,
       (SELECT count(*) FROM pg_stat_activity
         WHERE backend_type = 'client backend')::int                  AS client_connections,
       pg_is_in_recovery()                                            AS in_recovery,
       pg_has_role(current_user, 'pg_monitor', 'USAGE')               AS has_pg_monitor,
       (SELECT rolsuper FROM pg_roles WHERE rolname = current_user)   AS is_superuser
"""

DB_STATS_SQL = """
SELECT xact_commit, xact_rollback, blks_hit, blks_read, deadlocks, temp_files, temp_bytes,
       conflicts,
       round(100.0 * blks_hit / NULLIF(blks_hit + blks_read, 0), 2)::float AS cache_hit_ratio
FROM pg_stat_database
WHERE datname = current_database()
"""

STATE_COUNTS_SQL = """
SELECT COALESCE(state, 'unknown') AS state, count(*)::int AS count
FROM pg_stat_activity
WHERE backend_type = 'client backend'
GROUP BY 1
ORDER BY 2 DESC
"""


def overview() -> dict[str, Any]:
    info = fetch_one(OVERVIEW_SQL) or {}
    stats = fetch_one(DB_STATS_SQL) or {}
    states = fetch_all(STATE_COUNTS_SQL)
    sessions = list_sessions(include_idle=True)
    blocking = blocking_report()
    max_conn = info.get("max_connections") or 1
    return {
        "server": info,
        "stats": stats,
        "connection_states": states,
        "connection_utilization_pct": round(100.0 * info.get("client_connections", 0) / max_conn, 1),
        "counts": {
            "long_running": sum("long_running" in s["flags"] for s in sessions),
            "idle_in_transaction": sum("idle_in_transaction" in s["flags"] for s in sessions),
            "blocked": blocking["blocked_sessions"],
            "root_blockers": len(blocking["root_blockers"]),
        },
        "thresholds": {
            "long_query_seconds": settings.long_query_seconds,
            "idle_in_tx_seconds": settings.idle_in_tx_seconds,
        },
    }


# --------------------------------------------------------------------------- configuration

CONFIG_SETTINGS = (
    "max_connections", "shared_buffers", "effective_cache_size", "work_mem",
    "maintenance_work_mem", "statement_timeout", "idle_in_transaction_session_timeout",
    "lock_timeout", "deadlock_timeout", "log_min_duration_statement", "log_lock_waits",
    "autovacuum", "track_activity_query_size", "random_page_cost",
    "checkpoint_completion_target", "shared_preload_libraries", "fsync", "full_page_writes",
    "synchronous_commit", "max_wal_size", "wal_level", "track_io_timing",
)

CONFIG_SQL = """
SELECT name, setting, unit, boot_val, reset_val, source, context, pending_restart, short_desc
FROM pg_settings
WHERE name = ANY(%(names)s)
"""

_UNIT_BYTES = {"B": 1, "kB": 1024, "8kB": 8192, "MB": 1024 ** 2, "16MB": 16 * 1024 ** 2,
               "GB": 1024 ** 3}
_UNIT_MS = {"ms": 1, "s": 1000, "min": 60_000}


def _as_bytes(row: dict[str, Any]) -> int | None:
    unit = row.get("unit")
    if unit in _UNIT_BYTES:
        return int(float(row["setting"]) * _UNIT_BYTES[unit])
    return None


def _as_ms(row: dict[str, Any]) -> int | None:
    unit = row.get("unit")
    if unit in _UNIT_MS:
        return int(float(row["setting"]) * _UNIT_MS[unit])
    return None


def human_bytes(n: float | None) -> str:
    if n is None:
        return "-"
    for unit in ("B", "kB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n} B"


def _display(row: dict[str, Any]) -> str:
    b = _as_bytes(row)
    if b is not None:
        return human_bytes(b)
    ms = _as_ms(row)
    if ms is not None:
        return "0 (disabled)" if ms == 0 else f"{ms} ms" if ms < 1000 else f"{ms / 1000:g} s"
    unit = row.get("unit") or ""
    return f"{row['setting']} {unit}".strip()


def evaluate_config(conf: dict[str, dict[str, Any]], stats: dict[str, Any],
                    client_connections: int, memory_gb: float | None) -> list[dict[str, Any]]:
    """Pure rule engine (unit-tested): settings + runtime stats -> findings."""
    findings: list[dict[str, Any]] = []

    def add(severity: str, setting: str, title: str, detail: str, recommendation: str) -> None:
        row = conf.get(setting)
        findings.append({
            "severity": severity, "setting": setting, "title": title, "detail": detail,
            "recommendation": recommendation,
            "current": _display(row) if row else None,
        })

    def val(name: str) -> str | None:
        return conf[name]["setting"] if name in conf else None

    mem_bytes = memory_gb * 1024 ** 3 if memory_gb else None

    # durability
    if val("fsync") == "off":
        add("critical", "fsync", "fsync is disabled",
            "A crash or power loss can corrupt the database.", "Set fsync = on.")
    if val("full_page_writes") == "off":
        add("critical", "full_page_writes", "full_page_writes is disabled",
            "Torn pages after a crash cannot be repaired.", "Set full_page_writes = on.")
    if val("synchronous_commit") == "off":
        add("warning", "synchronous_commit", "synchronous_commit is off",
            "Recently committed transactions can be lost on crash.",
            "Use 'on' unless losing the last few transactions is acceptable.")
    if val("autovacuum") == "off":
        add("critical", "autovacuum", "autovacuum is disabled",
            "Dead tuples accumulate (bloat) and transaction ID wraparound becomes a risk.",
            "Set autovacuum = on.")

    # runaway-session protection
    if "statement_timeout" in conf and _as_ms(conf["statement_timeout"]) == 0:
        add("warning", "statement_timeout", "No global statement_timeout",
            "A runaway query can run forever and hold locks.",
            "Set statement_timeout per application role, e.g. ALTER ROLE app_user SET "
            "statement_timeout = '30s'.")
    if "idle_in_transaction_session_timeout" in conf and \
            _as_ms(conf["idle_in_transaction_session_timeout"]) == 0:
        add("warning", "idle_in_transaction_session_timeout",
            "Idle-in-transaction sessions are never killed",
            "A client that opens a transaction and forgets to COMMIT holds locks indefinitely "
            "and blocks vacuum.",
            "Set idle_in_transaction_session_timeout (e.g. '60s') for application roles.")
    if "lock_timeout" in conf and _as_ms(conf["lock_timeout"]) == 0:
        add("info", "lock_timeout", "No lock_timeout",
            "Statements wait for locks indefinitely, which lets lock queues pile up behind DDL.",
            "Set lock_timeout for migrations/DDL sessions (e.g. SET lock_timeout = '3s').")

    # observability
    if "log_min_duration_statement" in conf and _as_ms(conf["log_min_duration_statement"]) == -1:
        add("warning", "log_min_duration_statement", "Slow queries are not logged",
            "Without slow-query logging you cannot find long-running queries after the fact.",
            "Set log_min_duration_statement = '1s' (or lower).")
    if val("log_lock_waits") == "off":
        add("info", "log_lock_waits", "Lock waits are not logged",
            "Lock waits longer than deadlock_timeout leave no trace in the logs.",
            "Set log_lock_waits = on.")
    if "track_activity_query_size" in conf and int(val("track_activity_query_size") or 0) < 4096:
        add("info", "track_activity_query_size", "Query text in pg_stat_activity is truncated",
            f"Only the first {val('track_activity_query_size')} bytes of each query are visible.",
            "Raise track_activity_query_size to 4096 or more (needs restart).")
    if "pg_stat_statements" not in (val("shared_preload_libraries") or ""):
        add("info", "shared_preload_libraries", "pg_stat_statements is not loaded",
            "Per-query aggregate statistics are unavailable.",
            "Add pg_stat_statements to shared_preload_libraries and CREATE EXTENSION it.")
    if val("track_io_timing") == "off":
        add("info", "track_io_timing", "I/O timing is not tracked",
            "You cannot tell whether slow queries are I/O bound.",
            "Set track_io_timing = on (low overhead on modern hardware).")

    # capacity / memory
    max_conn = int(val("max_connections") or 0)
    if max_conn > 300:
        add("warning", "max_connections", "Very high max_connections",
            f"max_connections = {max_conn}. Each backend costs memory and CPU contention.",
            "Put a connection pooler (PgBouncer) in front and lower max_connections.")
    if max_conn and client_connections / max_conn >= 0.8:
        add("critical", "max_connections", "Connection slots almost exhausted",
            f"{client_connections} of {max_conn} connections in use.",
            "Find idle/leaked connections, add a pooler, or raise max_connections.")

    sb = _as_bytes(conf["shared_buffers"]) if "shared_buffers" in conf else None
    wm = _as_bytes(conf["work_mem"]) if "work_mem" in conf else None
    ecs = _as_bytes(conf["effective_cache_size"]) if "effective_cache_size" in conf else None
    if mem_bytes and sb is not None:
        ratio = sb / mem_bytes
        if ratio < 0.15:
            add("warning", "shared_buffers", "shared_buffers is small for this server",
                f"{human_bytes(sb)} is {ratio:.0%} of {memory_gb:g} GB RAM.",
                f"Typical starting point is ~25% of RAM ({human_bytes(mem_bytes * 0.25)}).")
        elif ratio > 0.4:
            add("warning", "shared_buffers", "shared_buffers is very large",
                f"{human_bytes(sb)} is {ratio:.0%} of RAM; leaves little for the OS cache.",
                "Keep shared_buffers around 25% of RAM.")
    elif sb is not None and sb <= 128 * 1024 ** 2:
        add("info", "shared_buffers", "shared_buffers is at the default (128 MB)",
            "The default is tuned for tiny machines.",
            "Set SERVER_MEMORY_GB for a precise check; typically ~25% of RAM.")
    if mem_bytes and ecs is not None and ecs / mem_bytes < 0.4:
        add("info", "effective_cache_size", "effective_cache_size is low",
            f"{human_bytes(ecs)} is {ecs / mem_bytes:.0%} of RAM; the planner may avoid index scans.",
            "Set effective_cache_size to ~50-75% of RAM.")
    if mem_bytes and wm is not None and max_conn and wm * max_conn > mem_bytes:
        add("warning", "work_mem", "work_mem x max_connections exceeds RAM",
            f"{human_bytes(wm)} x {max_conn} = {human_bytes(wm * max_conn)} > {memory_gb:g} GB.",
            "Lower work_mem globally and raise it per-session for heavy reports.")
    temp_files = (stats or {}).get("temp_files") or 0
    if temp_files > 0 and wm is not None:
        add("info", "work_mem", "Queries are spilling to temp files",
            f"{temp_files} temp files ({human_bytes((stats or {}).get('temp_bytes'))}) since stats reset.",
            "Find the sorts/hashes spilling (log_temp_files = 0) and raise work_mem for them.")

    # planner
    if "random_page_cost" in conf and float(val("random_page_cost") or 0) >= 4:
        add("info", "random_page_cost", "random_page_cost assumes spinning disks",
            f"random_page_cost = {val('random_page_cost')}.",
            "On SSD/NVMe storage use 1.1-1.5 so the planner favors index scans.")
    if "checkpoint_completion_target" in conf and float(val("checkpoint_completion_target") or 0) < 0.9:
        add("info", "checkpoint_completion_target", "Checkpoints are not spread out",
            f"checkpoint_completion_target = {val('checkpoint_completion_target')}.",
            "Set checkpoint_completion_target = 0.9 to smooth checkpoint I/O.")

    # runtime health
    if (stats or {}).get("deadlocks"):
        add("warning", "deadlock_timeout", "Deadlocks detected",
            f"{stats['deadlocks']} deadlocks since stats reset.",
            "Make transactions lock rows in a consistent order; enable log_lock_waits.")
    chr_ = (stats or {}).get("cache_hit_ratio")
    if chr_ is not None and chr_ < 95 and ((stats.get("blks_hit") or 0) + (stats.get("blks_read") or 0)) > 10_000:
        add("warning", "shared_buffers", "Low buffer cache hit ratio",
            f"Cache hit ratio is {chr_}%.",
            "Working set may not fit in memory: review shared_buffers and missing indexes.")

    for name, row in conf.items():
        if row.get("pending_restart"):
            add("warning", name, f"{name} changed but needs a restart",
                "The new value is not active yet.", "Schedule a restart to apply it.")

    order = {"critical": 0, "warning": 1, "info": 2}
    findings.sort(key=lambda f: order.get(f["severity"], 9))
    return findings


def config_checks() -> dict[str, Any]:
    rows = fetch_all(CONFIG_SQL, {"names": list(CONFIG_SETTINGS)})
    for r in rows:
        # Our own connection SETs short timeouts; report what other sessions actually get.
        if r["source"] == "session":
            r["setting"] = r["reset_val"]
            r["source"] = "server (overridden only for this tool's own session)"
    conf = {r["name"]: r for r in rows}
    stats = fetch_one(DB_STATS_SQL) or {}
    info = fetch_one(OVERVIEW_SQL) or {}
    findings = evaluate_config(conf, stats, info.get("client_connections", 0),
                               settings.server_memory_gb)
    return {
        "findings": findings,
        "settings": [{**r, "display": _display(r)} for r in sorted(rows, key=lambda r: r["name"])],
        "server_memory_gb": settings.server_memory_gb,
    }


# --------------------------------------------------------------------------- tables

TABLE_HEALTH_SQL = """
SELECT schemaname, relname,
       n_live_tup, n_dead_tup,
       round(100.0 * n_dead_tup / NULLIF(n_live_tup + n_dead_tup, 0), 2)::float AS dead_pct,
       seq_scan, idx_scan,
       last_vacuum, last_autovacuum, last_analyze, last_autoanalyze,
       pg_total_relation_size(relid) AS total_bytes
FROM pg_stat_user_tables
ORDER BY n_dead_tup DESC, pg_total_relation_size(relid) DESC
LIMIT 50
"""


def table_health() -> list[dict[str, Any]]:
    rows = fetch_all(TABLE_HEALTH_SQL)
    for r in rows:
        r["total_size"] = human_bytes(r["total_bytes"])
        notes = []
        if (r["dead_pct"] or 0) > 20 and (r["n_dead_tup"] or 0) > 1000:
            notes.append("High dead-tuple ratio: check autovacuum / long transactions")
        if (r["seq_scan"] or 0) > 1000 and (r["idx_scan"] or 0) == 0 and (r["n_live_tup"] or 0) > 10_000:
            notes.append("Only sequential scans on a large table: possible missing index")
        r["notes"] = notes
    return rows
