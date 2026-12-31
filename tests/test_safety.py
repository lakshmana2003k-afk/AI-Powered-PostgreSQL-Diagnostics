from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pytest

from app.config import Settings
from app.safety import TerminationRequest, check_api_key, evaluate

BASE = Settings.from_env()
S = replace(BASE, read_only=False, admin_api_key="k", min_terminate_age_seconds=10,
            protected_users=("postgres",), protected_applications=("pgbouncer",),
            protected_databases=("billing",), allow_superuser_termination=False,
            app_name="pg-diagnostics")
START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def session(**kw):
    s = {"pid": 42, "username": "app_user", "database": "pgdiag", "application_name": "web",
         "backend_type": "client backend", "state": "active", "is_superuser": False,
         "is_self": False, "query_start": START, "state_change": START, "backend_start": START, "xact_start": START, "activity_seconds": 60.0,
         "blocking": []}
    s.update(kw)
    return s


def req(**kw):
    base = {"mode": "cancel", "reason": "runaway report query", "operator": "alice",
            "expected_backend_start": START, "expected_query_start": START, "expected_state_change": START}
    base.update(kw)
    return TerminationRequest(**base)


def test_allows_normal_long_running_session():
    d = evaluate(session(), req(), S)
    assert d.allowed and not d.violations


@pytest.mark.parametrize("overrides, fragment", [
    ({"is_self": True}, "own connections"),
    ({"application_name": "pg-diagnostics"}, "own connections"),
    ({"backend_type": "autovacuum worker"}, "client backends"),
    ({"username": "postgres"}, "protected"),
    ({"application_name": "pgbouncer-1"}, "protected"),
    ({"database": "billing"}, "protected"),
    ({"is_superuser": True}, "superuser"),
    ({"activity_seconds": 2.0}, "minimum"),
    ({"backend_start": START + timedelta(seconds=5)}, "PID was reused"),
])
def test_refusals(overrides, fragment):
    d = evaluate(session(**overrides), req(), S)
    assert not d.allowed
    assert any(fragment in v for v in d.violations)


def test_missing_session_refused():
    assert not evaluate(None, req(), S).allowed


def test_read_only_and_missing_key_refuse():
    assert not evaluate(session(), req(), replace(S, read_only=True)).allowed
    assert not evaluate(session(), req(), replace(S, admin_api_key="")).allowed


def test_cancel_on_idle_in_tx_refused():
    d = evaluate(session(state="idle in transaction"), req(mode="cancel"), S)
    assert not d.allowed


def test_reason_is_required():
    with pytest.raises(Exception):
        TerminationRequest(mode="cancel", reason="short", operator="al")


def test_api_key_check():
    assert check_api_key(S, "k")
    assert not check_api_key(S, "nope")
    assert not check_api_key(S, None)
    assert not check_api_key(replace(S, admin_api_key=""), "")


@pytest.mark.parametrize("field", ["backend_start", "query_start", "state_change"])
def test_stale_or_missing_timestamp(field):
    assert not evaluate(session(**{field: START + timedelta(microseconds=1)}), req(), S).allowed
    with pytest.raises(ValueError):
        req(**{"expected_" + field: None})
