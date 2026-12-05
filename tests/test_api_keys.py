"""Machine access to /api/v1: API keys, scopes, rate limit, pagination and the OpenAPI document."""

from __future__ import annotations

import hashlib
import re
from datetime import timedelta

import pytest

from biblion.extensions import db
from biblion.integrations import api_keys
from biblion.models import ApiKey, AuditLog, Module, utcnow


def make_key(app, *scopes, expires_in_days=None):
    with app.app_context():
        key, secret = api_keys.create_key(name="DEMO system", scopes=scopes or ("curriculum:read",),
                                          expires_in_days=expires_in_days)
        db.session.commit()
        return key.id, secret


def bearer(secret):
    return {"Authorization": f"Bearer {secret}"}


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    api_keys.rate_limiter.reset()
    yield
    api_keys.rate_limiter.reset()


def test_key_is_stored_hashed_and_authenticates_statelessly(app, client):
    key_id, secret = make_key(app, "curriculum:read")
    with app.app_context():
        row = db.session.get(ApiKey, key_id)
        assert row.key_hash == hashlib.sha256(secret.encode()).hexdigest()
        assert secret not in (row.prefix, row.key_hash) and secret.startswith(row.prefix)
        assert row.last_used_at is None
    response = client.get("/api/v1/modules", headers=bearer(secret))
    assert response.status_code == 200
    body = response.get_json()
    assert body["modules"] and body["pagination"]["page"] == 1
    assert all(m["publication_status"] == "published" for m in body["modules"])
    assert "Set-Cookie" not in response.headers
    assert response.headers["X-RateLimit-Limit"]
    with app.app_context():
        assert db.session.get(ApiKey, key_id).last_used_at is not None


def test_missing_unknown_revoked_and_expired_keys_are_refused(app, client):
    anonymous = client.get("/api/v1/modules")
    assert anonymous.status_code == 401 and anonymous.get_json()["code"] == "unauthorized"
    unknown = client.get("/api/v1/modules", headers=bearer("bib_not-a-real-key"))
    assert unknown.status_code == 401 and unknown.get_json() == {
        "ok": False, "error": "The API key is unknown, revoked or expired.", "code": "invalid_api_key"}

    key_id, secret = make_key(app, "curriculum:read")
    with app.app_context():
        db.session.get(ApiKey, key_id).revoked_at = utcnow()
        db.session.commit()
    assert client.get("/api/v1/modules", headers=bearer(secret)).status_code == 401

    key_id, secret = make_key(app, "curriculum:read", expires_in_days=30)
    assert client.get("/api/v1/departments", headers=bearer(secret)).status_code == 200
    with app.app_context():
        db.session.get(ApiKey, key_id).expires_at = utcnow() - timedelta(minutes=1)
        db.session.commit()
    assert client.get("/api/v1/departments", headers=bearer(secret)).status_code == 401


def test_scopes_are_enforced(app, client, seeded):
    _, curriculum_only = make_key(app, "curriculum:read")
    headers = bearer(curriculum_only)
    for path in ("/api/v1/institution", "/api/v1/departments", "/api/v1/programmes", "/api/v1/levels",
                 "/api/v1/curriculum", "/api/v1/curriculum/versions", f"/api/v1/modules/{seeded['module_id']}"):
        assert client.get(path, headers=headers).status_code == 200, path
    for path in ("/api/v1/resources", "/api/v1/users"):
        denied = client.get(path, headers=headers)
        assert denied.status_code == 403 and denied.get_json()["code"] == "insufficient_scope", path
    personal = client.get("/api/v1/me/academic-context", headers=headers)
    assert personal.status_code == 403 and personal.get_json()["code"] == "session_required"
    ai = client.post("/api/v1/ai/ask", json={"question": "Hi"}, headers=headers)
    assert ai.status_code == 403 and ai.get_json()["code"] == "session_required"

    _, resources_key = make_key(app, "resources:read")
    listed = client.get("/api/v1/resources", headers=bearer(resources_key)).get_json()["resources"]
    assert listed and all(r["verification_status"] == "verified" for r in listed)
    assert all(r["view_url"].startswith("http") for r in listed)


def test_user_directory_hides_identity_without_scope(app, client, admin):
    _, basic = make_key(app, "users:read")
    users = client.get("/api/v1/users?role=student", headers=bearer(basic)).get_json()["users"]
    assert users and all(u["role"] == "student" for u in users)
    assert all("email" not in u and "registration_number" not in u for u in users)
    assert "placement" in users[0]
    assert all("password" not in str(u) for u in users)

    _, identity = make_key(app, "users:identity")
    with app.app_context():
        assert "users:read" in api_keys.authenticate(identity).scope_list
    detail = client.get(f"/api/v1/users/{users[0]['id']}", headers=bearer(identity)).get_json()["user"]
    assert "@" in detail["email"]

    assert admin.get("/api/v1/users").status_code == 200
    assert client.get("/api/v1/users?role=wizard", headers=bearer(basic)).status_code == 400


def test_session_users_cannot_read_directory(student, lecturer):
    assert student.get("/api/v1/users").status_code == 403
    assert lecturer.get("/api/v1/users").status_code == 403


def test_rate_limit_per_key(app, client, monkeypatch):
    monkeypatch.setitem(app.config, "API_RATE_LIMIT_PER_MINUTE", 3)
    _, secret = make_key(app, "curriculum:read")
    _, other = make_key(app, "curriculum:read")
    for _ in range(3):
        assert client.get("/api/v1/departments", headers=bearer(secret)).status_code == 200
    limited = client.get("/api/v1/departments", headers=bearer(secret))
    assert limited.status_code == 429 and limited.get_json()["code"] == "rate_limited"
    assert int(limited.headers["Retry-After"]) > 0
    assert client.get("/api/v1/departments", headers=bearer(other)).status_code == 200


def test_pagination_and_filters(app, client, seeded):
    _, secret = make_key(app, "curriculum:read")
    headers = bearer(secret)
    first = client.get("/api/v1/modules?per_page=1&page=1", headers=headers).get_json()
    second = client.get("/api/v1/modules?per_page=1&page=2", headers=headers).get_json()
    assert len(first["modules"]) == 1 and first["pagination"]["next_page"] == 2
    assert first["pagination"]["total"] > 1
    assert first["modules"][0]["id"] != second["modules"][0]["id"]

    bad = client.get("/api/v1/modules?per_page=9999", headers=headers)
    assert bad.status_code == 400 and bad.get_json()["code"] == "invalid_parameter"
    assert client.get("/api/v1/modules?updated_since=yesterday", headers=headers).status_code == 400
    future = client.get("/api/v1/modules?updated_since=2999-01-01T00:00:00Z", headers=headers).get_json()
    assert future["modules"] == [] and future["pagination"]["total"] == 0

    in_programme = client.get(f"/api/v1/modules?programme_id={seeded['programme_id']}&per_page=500",
                              headers=headers).get_json()["modules"]
    assert in_programme and {m["programme_id"] for m in in_programme} == {seeded["programme_id"]}
    module = in_programme[0]
    narrowed = client.get(f"/api/v1/modules?programme_id={seeded['programme_id']}&level={module['nta_level']}"
                          f"&semester={module['semester']}&per_page=500", headers=headers).get_json()["modules"]
    assert narrowed and all(m["nta_level"] == module["nta_level"] for m in narrowed)
    if module["code"]:
        by_code = client.get(f"/api/v1/modules?code={module['code'].lower()}", headers=headers).get_json()
        assert module["id"] in {m["id"] for m in by_code["modules"]}


def test_keys_see_published_modules_and_archived_on_request(app, client, hod_module_id):
    _, secret = make_key(app, "curriculum:read")
    headers = bearer(secret)
    assert client.get(f"/api/v1/modules/{hod_module_id}", headers=headers).status_code == 200
    with app.app_context():
        module = db.session.get(Module, hod_module_id)
        module.publication_status, module.is_active = "archived", False
        db.session.commit()
    assert client.get(f"/api/v1/modules/{hod_module_id}", headers=headers).status_code == 404
    archived = client.get(f"/api/v1/modules/{hod_module_id}?include_archived=1", headers=headers).get_json()
    assert archived["module"]["is_archived"] is True
    with app.app_context():
        db.session.get(Module, hod_module_id).publication_status = "draft"
        db.session.commit()
    assert client.get(f"/api/v1/modules/{hod_module_id}?include_archived=1", headers=headers).status_code == 404


def test_browser_session_keeps_working(student):
    body = student.get("/api/v1/modules").get_json()
    assert "modules" in body and "pagination" in body
    assert student.get("/api/v1/institution").get_json()["institution"]["short_name"]


def test_health_openapi_and_unknown_paths_are_json(client):
    health = client.get("/api/v1/health")
    assert health.status_code == 200 and health.get_json()["database"] == "ok"
    spec = client.get("/api/v1/openapi.json").get_json()
    assert spec["openapi"].startswith("3.1") and "curriculum.published" in spec["webhooks"]
    missing = client.get("/api/v1/does-not-exist")
    assert missing.status_code == 404 and missing.get_json()["code"] == "not_found"


def test_openapi_documents_every_api_route(app):
    from biblion.integrations.openapi import build_spec
    spec_paths = build_spec()["paths"]
    routes = {}
    for rule in app.url_map.iter_rules():
        if rule.rule.startswith("/api/v1/"):
            path = re.sub(r"<(?:[^:<>]+:)?([^<>]+)>", r"{\1}", rule.rule[len("/api/v1"):])
            routes.setdefault(path, set()).update(m.lower() for m in rule.methods - {"HEAD", "OPTIONS"})
    assert set(routes) == set(spec_paths), set(routes) ^ set(spec_paths)
    for path, methods in routes.items():
        assert methods == set(spec_paths[path]), path


def test_admin_creates_and_revokes_keys_with_audit(app, admin, client, student):
    assert student.get("/admin/integrations").status_code == 403
    assert admin.get("/admin/integrations").status_code == 200
    created = admin.post("/admin/integrations/keys", data={
        "name": "DEMO timetable", "scopes": ["curriculum:read", "not-a-scope"], "expires": "30"})
    assert created.status_code == 200 and "no-store" in created.headers["Cache-Control"]
    secret = re.search(r'value="(bib_[^"]+)"', created.get_data(as_text=True)).group(1)
    assert client.get("/api/v1/departments", headers=bearer(secret)).status_code == 200
    with app.app_context():
        key = ApiKey.query.filter_by(key_hash=api_keys.hash_key(secret)).one()
        assert key.scope_list == ["curriculum:read"] and key.expires_at is not None
        key_id = key.id
    # The secret is shown once: the list page never contains it.
    assert secret not in admin.get("/admin/integrations").get_data(as_text=True)

    assert admin.post(f"/admin/integrations/keys/{key_id}/revoke").status_code == 302
    assert client.get("/api/v1/departments", headers=bearer(secret)).status_code == 401
    with app.app_context():
        actions = {row.action for row in AuditLog.query.filter_by(target_type="ApiKey", target_id=str(key_id))}
    assert actions == {"api_key.created", "api_key.revoked"}

    rejected = admin.post("/admin/integrations/keys", data={"name": "No scopes"})
    assert rejected.status_code == 302
