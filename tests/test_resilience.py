"""The site stays up when the database does not, and recovers by itself."""

from __future__ import annotations

import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session

from biblion import database
from biblion.factory import create_app

UNREACHABLE = "postgresql+psycopg://u:p@127.0.0.1:1/x"


def _outage(*_args, **_kwargs):
    raise OperationalError("SELECT 1", {}, Exception("FATAL: Tenant or user not found"))


@pytest.fixture(scope="module")
def offline_app():
    """A second app whose database cannot be reached, as when Supabase pauses the project."""
    app = create_app({
        "SQLALCHEMY_DATABASE_URI": UNREACHABLE,
        "SQLALCHEMY_ENGINE_OPTIONS": {"pool_pre_ping": True, "connect_args": {"connect_timeout": 2}},
        "TESTING": True, "WTF_CSRF_ENABLED": False,
    })
    return app


@pytest.fixture
def db_state(app):
    """Restore the shared app's database state after a test changes it."""
    state = database._state(app)
    saved = dict(state)
    yield state
    state.clear()
    state.update(saved)


def test_app_boots_without_database(offline_app):
    assert not database.is_ready(offline_app)
    client = offline_app.test_client()
    health = client.get("/health")
    assert health.status_code == 200
    assert health.get_json() == {"status": "ok", "database": "unavailable"}
    assert client.get("/health/db").status_code == 503


@pytest.mark.parametrize("path", ["/", "/login", "/student/dashboard", "/no-such-page"])
def test_pages_show_maintenance(offline_app, path):
    response = offline_app.test_client().get(path)
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "30"
    assert b"Back in a moment" in response.data


def test_api_and_ajax_get_json(offline_app):
    client = offline_app.test_client()
    for response in (
        client.get("/api/v1/programmes"),
        client.post("/ai/ask", json={"question": "x"}),
        client.post("/lecturer/resources/1/delete", headers={"X-CSRFToken": "t"}),
        client.get("/notifications", headers={"Accept": "application/json"}),
    ):
        assert response.status_code == 503
        assert response.get_json()["ok"] is False


def test_static_and_offline_assets_need_no_database(offline_app):
    client = offline_app.test_client()
    assert client.get("/sw.js").status_code == 200
    assert client.get("/static/css/tokens.css").status_code == 200


def test_start_up_failure_then_recovery(app, client, db_state, monkeypatch):
    db_state.update(ready=False, last_attempt=0.0)
    monkeypatch.setattr(database, "apply_schema_migrations", _outage)
    assert client.get("/").status_code == 503
    assert client.get("/health").get_json()["database"] == "unavailable"

    monkeypatch.undo()
    monkeypatch.setattr(database, "RETRY_SECONDS", 0)
    assert client.get("/").status_code == 200
    assert database.is_ready(app)
    assert client.get("/health").get_json() == {"status": "ok", "database": "ok"}


def test_outage_mid_request_then_recovery(app, student, db_state, monkeypatch):
    assert student.get("/notifications").status_code == 200

    monkeypatch.setattr(Session, "execute", _outage)
    page = student.get("/notifications")
    assert page.status_code == 503 and b"Back in a moment" in page.data
    ajax = student.post("/notifications/read-all", headers={"X-CSRFToken": "t"})
    assert ajax.status_code == 503 and ajax.get_json()["ok"] is False
    assert student.get("/health/db").status_code == 503

    # Briefly after a failure, requests skip the database instead of waiting on it.
    monkeypatch.undo()
    assert database.cooling_down(app)
    assert student.get("/notifications").status_code == 503

    monkeypatch.setattr(database, "COOL_DOWN_SECONDS", 0)
    assert student.get("/notifications").status_code == 200
    assert student.get("/health/db").get_json() == {"status": "ok", "database": "ok"}


def test_health_never_touches_database(client, monkeypatch):
    monkeypatch.setattr(Session, "execute", _outage)
    assert client.get("/health").status_code == 200


def test_unexpected_database_error_is_a_clean_500(student, monkeypatch):
    from sqlalchemy.exc import ProgrammingError

    def broken(*_args, **_kwargs):
        raise ProgrammingError("SELECT", {}, Exception("bug"))

    monkeypatch.setattr(Session, "execute", broken)
    response = student.get("/notifications")
    assert response.status_code == 500
    assert b"<html" in response.data.lower()
