"""API smoke tests that need no database or LM Studio."""
from fastapi.testclient import TestClient

from app.main import app


def test_health_reports_dependencies_down():
    with TestClient(app) as c:
        r = c.get("/api/health", headers={"X-Admin-Key": "test-only"})
        assert r.status_code == 200
        body = r.json()
        assert body["database"]["ok"] is False
        assert body["llm"]["available"] is False


def test_diagnostics_return_503_when_db_down():
    with TestClient(app) as c:
        assert c.get("/api/overview", headers={"X-Admin-Key": "test-only"}).status_code == 503


def test_terminate_requires_key():
    with TestClient(app) as c:
        r = c.post("/api/sessions/123/terminate",
                   json={"mode": "cancel", "reason": "testing the guard", "operator": "ci"})
        assert r.status_code in (401, 403)


def test_ui_served():
    with TestClient(app) as c:
        assert "PG Diagnostics" in c.get("/").text
        assert c.get("/static/app.js").status_code == 200


def test_authenticated_api_only():
    c = TestClient(app)
    for path in ("audit", "sessions", "locks/blocking", "config/checks", "health"):
        assert c.get("/api/" + path).status_code == 401
    assert c.post("/api/diagnostics/analyze").status_code == 401
    assert c.get("/api/products").status_code == 404
    assert c.post("/api/sessions/1/terminate", headers={"X-Admin-Key": "test-only"},
                  json={"operator":"ci", "reason":"testing the guard"}).status_code == 422
