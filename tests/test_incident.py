"""Opt in with PGDIAG_TEST_ADMIN_DSN. Creates and removes its own temporary database."""
import json
import os
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path

import psycopg
import pytest
from psycopg import sql

from app import actions, analysis, db, diagnostics
from app.safety import TerminationRequest
from app.llm import LMStudioClient
from app.main import app
from fastapi.testclient import TestClient

ADMIN = os.getenv("PGDIAG_TEST_ADMIN_DSN")
pytestmark = pytest.mark.skipif(not ADMIN, reason="requires local test PostgreSQL")


@pytest.fixture
def isolated(monkeypatch):
    name = "pgdiag_test_" + uuid.uuid4().hex
    identifier = sql.Identifier(name)
    with psycopg.connect(ADMIN, autocommit=True) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(identifier))
        try:
            dsn = psycopg.conninfo.make_conninfo(ADMIN, dbname=name)
            cfg = replace(db.settings, database_url=dsn, read_only=False,
                          min_terminate_age_seconds=0, max_terminations_per_minute=1,
                          allow_superuser_termination=True, protected_users=(),
                          protected_databases=(), protected_applications=())
            monkeypatch.setattr(db, "settings", cfg)
            monkeypatch.setattr(actions, "settings", cfg)
            db.close_pool()
            root = Path(__file__).resolve().parents[1]
            with db.get_conn() as conn:
                for f in ("schema.sql", "seed.sql"):
                    conn.execute((root / "sql" / f).read_text())
            actions.ensure_audit_table()
            yield dsn
        finally:
            db.close_pool()
            admin.execute(sql.SQL("DROP DATABASE {}").format(identifier))


def test_lock_incident(isolated, monkeypatch):
    with psycopg.connect(isolated) as holder, psycopg.connect(isolated) as waiter:
        holder.execute("UPDATE inventory SET quantity=10 WHERE product_id=1 /* private_literal */")
        pid = waiter.info.backend_pid
        waiter.execute("SET statement_timeout='30s'")
        with ThreadPoolExecutor() as pool:
            job = pool.submit(waiter.execute, "UPDATE inventory SET quantity=11 WHERE product_id=1")
            try:
                for _ in range(100):
                    edges = [e for e in diagnostics.blocking_report()["edges"] if e["blocked_pid"] == pid]
                    if edges and edges[0]["blocked_seconds"] is not None:
                        break
                    time.sleep(.02)
                assert edges[0]["blocking_pid"] == holder.info.backend_pid
                assert edges[0]["blocked_seconds"] >= 0
                data = analysis.snapshot()
                assert any(r["pid"] == holder.info.backend_pid for r in data["root_blockers"])
                assert "private_literal" not in json.dumps(data)
                session = diagnostics.get_session(pid)
                req = TerminationRequest(operator="ci", reason="cancel test waiter",
                    **{"expected_" + k: session[k] for k in ("backend_start","query_start","state_change")})
                assert actions.execute(pid, req, None)["executed"]
                with pytest.raises(psycopg.errors.QueryCanceled):
                    job.result(timeout=3)
                assert actions.audit_entries()[0]["outcome"].startswith("statement")
                if os.getenv("PGDIAG_LIVE_LLM"):
                    monkeypatch.setattr(analysis, "snapshot", lambda: data)
                    monkeypatch.setattr(analysis, "LMStudioClient",
                                        lambda: LMStudioClient("http://127.0.0.1:1234/v1", model=""))
                    response = TestClient(app).post("/api/diagnostics/analyze",
                                                    headers={"X-Admin-Key": "test-only"})
                    assert response.status_code == 200
                    result = response.json()
                    print(result["model"], result["report"]["summary"])
            finally:
                holder.rollback()
                waiter.rollback()


def test_concurrent_reservations(isolated):
    entry = dict(operator="ci", client_ip=None, action="cancel", dry_run=False,
                 target_pid=1, target_user=None, target_database=None, target_app=None,
                 target_query=None, reason="test reservation", violations=[], warnings=[])
    with ThreadPoolExecutor(4) as pool:
        ids = list(pool.map(actions._reserve, [entry]*4))
    assert sum(i is not None for i in ids) == 1




def test_stale_activity_at_signal_time(isolated, monkeypatch):
    with psycopg.connect(isolated, autocommit=True) as target:
        target.execute("SELECT 1")
        pid = target.info.backend_pid
        session = diagnostics.get_session(pid)
        req = TerminationRequest(mode="terminate", operator="ci", reason="verify stale guard",
            **{"expected_" + k: session[k] for k in ("backend_start", "query_start", "state_change")})
        reserve = actions._reserve

        def change_activity(entry):
            audit_id = reserve(entry)
            target.execute("SELECT 2")
            return audit_id

        monkeypatch.setattr(actions, "_reserve", change_activity)
        result = actions.execute(pid, req, None)
        assert not result["executed"]
        assert target.execute("SELECT 3").fetchone() == (3,)
        assert actions.audit_entries()[0]["outcome"].startswith("failed")


def test_audit_failure_prevents_signal(isolated, monkeypatch):
    with psycopg.connect(isolated, autocommit=True) as target:
        target.execute("SELECT 1")
        pid = target.info.backend_pid
        session = diagnostics.get_session(pid)
        req = TerminationRequest(mode="terminate", operator="ci", reason="test audit failure",
            **{"expected_" + k: session[k] for k in ("backend_start", "query_start", "state_change")})

        def fail(entry):
            raise RuntimeError("audit unavailable")

        monkeypatch.setattr(actions, "_reserve", fail)
        with pytest.raises(db.DatabaseUnavailable):
            actions.execute(pid, req, None)
        assert target.execute("SELECT 4").fetchone() == (4,)
        assert "could not reserve" in actions.audit_entries()[0]["outcome"]
