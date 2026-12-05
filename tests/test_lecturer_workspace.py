"""Lecturer workspace: module search and claims, direct upload, the module
workspace page, in-place publish/hide and answers, and robustness."""

import io

import pytest

from conftest import db
from biblion.models import (
    AcademicQuestion, LecturerAssignment, Module, Notification, Resource, Topic, User,
)

AJAX = {"X-Requested-With": "XMLHttpRequest", "Accept": "application/json"}


def _lecturer_id(app, email="lecturer@dit.ac.tz"):
    with app.app_context():
        return User.query.filter_by(email=email).one().id


def _unassigned_module_id(app, lecturer_id):
    with app.app_context():
        mine = {a.module_id for a in LecturerAssignment.query.filter_by(lecturer_id=lecturer_id)}
        module = Module.query.filter(Module.id.notin_(mine or [-1])).first()
        return module.id if module else None


# ---------------------------------------------------------------- search & claims

def test_module_search_returns_limited_published_department_modules(app, approved_lecturer, hod_module_id):
    with app.app_context():
        module = db.session.get(Module, hod_module_id)
        code, name = module.code, module.name
        draft = Module(semester_id=module.semester_id, academic_year_id=module.academic_year_id,
                       code="DEMO-DRAFT-1", name="Academic Workflow Draft Only", module_type="core",
                       publication_status="draft", is_active=True)
        db.session.add(draft)
        db.session.commit()
        draft_id = draft.id

    data = approved_lecturer.get(f"/lecturer/modules/search?q={code}").get_json()
    assert data["ok"] and data["has_department"]
    hit = next(item for item in data["modules"] if item["id"] == hod_module_id)
    assert hit["code"] == code and hit["name"] == name
    assert hit["programme"] and hit["level"] and hit["semester"] and hit["claim"] is None

    words = approved_lecturer.get("/lecturer/modules/search?q=academic workflow").get_json()["modules"]
    assert hod_module_id in {item["id"] for item in words}
    assert draft_id not in {item["id"] for item in words}  # unpublished modules are never offered

    everything = approved_lecturer.get("/lecturer/modules/search?q=&limit=500").get_json()["modules"]
    assert 0 < len(everything) <= 20
    # LIKE wildcards are searched literally.
    assert approved_lecturer.get("/lecturer/modules/search?q=%25%25").get_json()["modules"] == []


def test_search_is_lecturer_only(student, client):
    assert student.get("/lecturer/modules/search?q=a").status_code == 403
    assert client.get("/lecturer/modules/search?q=a").status_code in (302, 401)


def test_home_search_works_without_javascript(approved_lecturer, hod_module_id, app):
    with app.app_context():
        code = db.session.get(Module, hod_module_id).code
    html = approved_lecturer.get(f"/lecturer/dashboard?q={code}").get_data(as_text=True)
    assert f'name="module_id" value="{hod_module_id}"' in html and ">Claim<" in html


def test_duplicate_claims_are_refused(app, hod, approved_lecturer, hod_module_id):
    def claim():
        return approved_lecturer.post("/lecturer/workspace", data={"action": "claim", "module_id": hod_module_id})

    def hod_alerts():
        with app.app_context():
            return Notification.query.filter_by(kind="module_claim").count()

    assert claim().status_code == 302
    alerts = hod_alerts()
    again = approved_lecturer.post("/lecturer/workspace", data={"action": "claim", "module_id": hod_module_id},
                                   headers=AJAX)
    assert again.get_json()["message"].endswith("already waiting for approval.")
    assert hod_alerts() == alerts
    with app.app_context():
        claims = LecturerAssignment.query.filter_by(lecturer_id=approved_lecturer.user_id, module_id=hod_module_id).all()
        assert len(claims) == 1 and claims[0].status == "pending"
        claim_id = claims[0].id
    found = approved_lecturer.get(f"/lecturer/modules/search?q=academic workflow").get_json()["modules"]
    assert next(item for item in found if item["id"] == hod_module_id)["claim"] == "pending"
    assert "Waiting for approval" in approved_lecturer.get("/lecturer/dashboard").get_data(as_text=True)

    assert hod.post(f"/department/module-claims/{claim_id}/approve").status_code == 302
    assert claim().status_code == 302
    with app.app_context():
        assert LecturerAssignment.query.filter_by(
            lecturer_id=approved_lecturer.user_id, module_id=hod_module_id).one().status == "approved"


def test_claim_rejects_bad_module_ids(approved_lecturer):
    for value in ("999999", "not-a-number", ""):
        response = approved_lecturer.post("/lecturer/workspace", data={"action": "claim", "module_id": value},
                                          headers=AJAX)
        assert response.status_code == 400 and response.get_json()["ok"] is False


# ---------------------------------------------------------------- direct upload

def _note(name="direct-note.txt", body=b"Direct upload content for the module."):
    return (io.BytesIO(body), name)


def test_direct_upload_only_into_approved_modules(app, lecturer, seeded):
    module_id = seeded["teaching_module_id"]
    page = lecturer.get(f"/lecturer/upload?module_id={module_id}").get_data(as_text=True)
    assert f'value="{module_id}" selected' in page

    response = lecturer.post("/lecturer/upload", data={
        "module_id": module_id, "title": "Direct upload note", "resource_type": "notes", "verified": "on",
        "file": _note(),
    }, content_type="multipart/form-data")
    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/lecturer/module/{module_id}/content#resources")
    with app.app_context():
        resource = Resource.query.filter_by(title="Direct upload note").one()
        assert resource.module_id == module_id and resource.is_verified

    other = _unassigned_module_id(app, _lecturer_id(app))
    if other is None:
        pytest.skip("seed data has no unassigned module")
    refused = lecturer.post("/lecturer/upload", data={
        "module_id": other, "title": "Must not land", "file": _note(),
    }, content_type="multipart/form-data", headers=AJAX)
    assert refused.status_code == 400 and refused.get_json()["field"] == "module_id"
    with app.app_context():
        assert Resource.query.filter_by(title="Must not land").count() == 0
    assert lecturer.post(f"/lecturer/upload/module/{other}", data={"title": "x"}).status_code == 403
    assert lecturer.post("/lecturer/upload/module/999999", data={"title": "x"}).status_code == 404


def test_ajax_upload_reports_errors_inline_and_succeeds_with_redirect(app, lecturer, seeded):
    module_id = seeded["teaching_module_id"]
    bad_type = lecturer.post("/lecturer/upload", data={
        "module_id": module_id, "title": "Bad type", "file": _note("script.exe"),
    }, content_type="multipart/form-data", headers=AJAX)
    assert bad_type.status_code == 400
    assert bad_type.get_json() == {"ok": False, "field": "file", "error": bad_type.get_json()["error"]}
    assert "Unsupported file type" in bad_type.get_json()["error"]

    missing = lecturer.post("/lecturer/upload", data={"module_id": module_id, "title": "Nothing attached"},
                            headers=AJAX)
    assert missing.status_code == 400 and missing.get_json()["field"] == "file"

    no_title = lecturer.post("/lecturer/upload", data={"module_id": module_id, "external_url": "https://example.org"},
                             headers=AJAX)
    assert no_title.get_json()["field"] == "title"

    with app.app_context():
        foreign_topic = Topic.query.filter(Topic.module_id != module_id).first()
    if foreign_topic:
        wrong_topic = lecturer.post("/lecturer/upload", data={
            "module_id": module_id, "title": "Wrong topic", "external_url": "https://example.org",
            "topic_id": foreign_topic.id,
        }, headers=AJAX)
        assert wrong_topic.get_json()["field"] == "topic_id"

    ok = lecturer.post(f"/lecturer/upload/module/{module_id}", data={
        "title": "Ajax upload note", "file": _note(), "next": f"/lecturer/module/{module_id}/content#resources",
    }, content_type="multipart/form-data", headers=AJAX)
    data = ok.get_json()
    assert ok.status_code == 200 and data["ok"] and data["redirect"].endswith("#resources")
    with app.app_context():
        assert not db.session.get(Resource, data["resource_id"]).is_verified  # unticked = hidden


def test_storage_failure_is_a_clear_message_not_a_500(app, lecturer, seeded, monkeypatch):
    from biblion.files.storage import StorageError
    import biblion.routes.lecturer as lecturer_routes

    def broken(*_args, **_kwargs):
        raise StorageError("bucket unavailable")

    monkeypatch.setattr(lecturer_routes, "stage_uploaded_file", broken)
    module_id = seeded["teaching_module_id"]
    response = lecturer.post("/lecturer/upload", data={
        "module_id": module_id, "title": "Storage down note", "file": _note(),
    }, content_type="multipart/form-data", follow_redirects=True)
    assert response.status_code == 200
    assert b"could not be stored" in response.data
    with app.app_context():
        assert Resource.query.filter_by(title="Storage down note").count() == 0


# ---------------------------------------------------------------- module workspace

def test_module_workspace_access_control(app, lecturer, student, approved_lecturer, seeded):
    module_id = seeded["teaching_module_id"]
    html = lecturer.get(f"/lecturer/module/{module_id}/content").get_data(as_text=True)
    for anchor in ('id="resources"', 'id="upload"', 'id="topics"', 'id="questions"', 'id="announcements"', 'id="students"'):
        assert anchor in html
    assert "js/lecturer.js" in html
    assert approved_lecturer.get(f"/lecturer/module/{module_id}/content").status_code == 200

    assert lecturer.get("/lecturer/module/999999/content").status_code == 404
    assert lecturer.get("/lecturer/module/999999/insights").status_code == 404
    assert lecturer.post("/lecturer/module/999999/topics/1/move", data={"direction": "up"}).status_code == 404
    assert lecturer.post(f"/lecturer/module/{module_id}/topics/999999/update", data={"title": "x"}).status_code == 404
    assert student.get(f"/lecturer/module/{module_id}/content").status_code == 403
    other = _unassigned_module_id(app, _lecturer_id(app))
    if other:
        assert lecturer.get(f"/lecturer/module/{other}/content").status_code == 403
        assert lecturer.get(f"/lecturer/module/{other}/insights").status_code == 403


def test_inline_publish_hide_and_delete_return_to_workspace(app, lecturer, approved_lecturer, seeded):
    module_id = seeded["teaching_module_id"]
    lecturer.post("/lecturer/upload", data={
        "module_id": module_id, "title": "Toggle me", "external_url": "https://example.org/toggle", "verified": "on",
    })
    with app.app_context():
        resource_id = Resource.query.filter_by(title="Toggle me").one().id

    hidden = lecturer.post(f"/lecturer/resources/{resource_id}/visibility", data={"published": "0"}, headers=AJAX)
    assert hidden.get_json()["published"] is False
    with app.app_context():
        assert db.session.get(Resource, resource_id).verification_status == "pending"
    shown = lecturer.post(f"/lecturer/resources/{resource_id}/visibility", data={"published": "1"})
    assert shown.headers["Location"].endswith(f"/lecturer/module/{module_id}/content#resources")
    with app.app_context():
        assert db.session.get(Resource, resource_id).is_verified

    # Another lecturer of the same module cannot change it.
    assert approved_lecturer.post(f"/lecturer/resources/{resource_id}/visibility", data={"published": "0"}).status_code == 403
    assert lecturer.post("/lecturer/resources/999999/visibility").status_code == 404
    assert lecturer.get("/lecturer/resources/999999/edit").status_code == 404

    # Unsafe "next" values are ignored.
    deleted = lecturer.post(f"/lecturer/resources/{resource_id}/delete", data={"next": "https://evil.example/"})
    assert deleted.headers["Location"].endswith("/lecturer/resources")
    with app.app_context():
        assert db.session.get(Resource, resource_id) is None


def test_inline_answer_returns_json(app, lecturer, new_student, seeded):
    module_id = seeded["teaching_module_id"]
    lecturer_id = _lecturer_id(app)
    assert new_student.post("/questions", data={
        "module_id": module_id, "lecturer_id": lecturer_id,
        "subject": "Inline answer check", "body": "Could you explain the inline answer workflow please?",
    }).status_code == 302
    with app.app_context():
        question_id = AcademicQuestion.query.filter_by(subject="Inline answer check").one().id

    inbox = lecturer.get(f"/lecturer/questions?module_id={module_id}&status=open").get_data(as_text=True)
    assert "Inline answer check" in inbox
    workspace = lecturer.get(f"/lecturer/module/{module_id}/content").get_data(as_text=True)
    assert "Inline answer check" in workspace

    too_short = lecturer.post(f"/lecturer/questions/{question_id}/respond",
                              data={"status": "answered", "answer": ""}, headers=AJAX)
    assert too_short.status_code == 400 and too_short.get_json()["field"] == "answer"
    answered = lecturer.post(f"/lecturer/questions/{question_id}/respond",
                             data={"status": "answered", "answer": "Here is how it works."}, headers=AJAX)
    assert answered.get_json()["status_key"] == "answered"
    assert "Inline answer check" not in lecturer.get("/lecturer/questions?status=open").get_data(as_text=True)
    assert lecturer.post("/lecturer/questions/999999/respond", data={"status": "closed"}).status_code == 404
