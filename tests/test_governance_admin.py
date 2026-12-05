"""Curriculum Administrator workspace: dashboard, duplicates panel, students and audit filters."""

import pytest

from conftest import db, user_id
from biblion.models import AcademicYear, AuditLog, Module, User
from biblion.routes.admin import department_overview, possible_duplicates

JSON = {"Accept": "application/json"}


def _add(seeded, code, name):
    year = AcademicYear.query.filter_by(department_id=seeded["department_id"], is_current=True).one()
    module = Module(semester_id=seeded["semester_id"], academic_year_id=year.id, code=code, name=name,
                    module_type="core", publication_status="published", is_active=True, provenance="prospectus")
    db.session.add(module)
    db.session.commit()
    return module.id


@pytest.fixture
def printed_duplicates(app, seeded):
    """Same code, different names (a printing error) and same code, same name (an exact duplicate)."""
    with app.app_context():
        ids = [_add(seeded, "DUPE 07101", "DEMO Printed Name One"),
               _add(seeded, "dupe  07101", "DEMO Printed Name Two"),
               _add(seeded, "EXACT 07102", "DEMO Exact Twin"),
               _add(seeded, "EXACT 07102", "demo  exact twin")]
    yield ids
    with app.app_context():
        for module_id in ids:
            module = db.session.get(Module, module_id)
            module.publication_status, module.is_active = "archived", False
        db.session.commit()


def test_duplicates_panel_lists_shared_codes_with_different_names(app, admin, printed_duplicates):
    with app.app_context():
        groups = possible_duplicates()
        printed = [group for group in groups if group["code"] == "DUPE 07101"]
        assert len(printed) == 1
        assert {module.name for module in printed[0]["modules"]} == {"DEMO Printed Name One", "DEMO Printed Name Two"}
        assert not any(group["code"] == "EXACT 07102" for group in groups), "exact duplicates are merged, not shown"
    page = admin.get("/admin").data.decode()
    assert "Possible duplicates" in page and "DEMO Printed Name Two" in page
    assert "merged automatically" in page and "DEMO Exact Twin" not in page
    with app.app_context():
        # Shown only: nothing was changed.
        assert all(db.session.get(Module, module_id).is_published for module_id in printed_duplicates)


def test_archived_modules_are_not_duplicates(app, printed_duplicates):
    with app.app_context():
        module = db.session.get(Module, printed_duplicates[1])
        module.publication_status, module.is_active = "archived", False
        db.session.commit()
        assert not any(group["code"] == "DUPE 07101" for group in possible_duplicates())


def test_dashboard_shows_live_state_and_department_overview(app, admin, seeded):
    page = admin.get("/admin").data.decode()
    assert "Live prospectus" in page and "Publish history" in page and "Upload prospectus" in page
    assert "Departments" in page and "Not placed" in page
    with app.app_context():
        rows = {row["department"].id: row for row in department_overview()}
        row = rows[seeded["department_id"]]
        assert row["modules"] > 0 and row["programmes"] > 0 and row["students"] > 0
        assert row["no_lecturer"] <= row["modules"]
        assert row["department"].name in page


def test_dashboard_uses_the_institution_name(app, admin):
    page = admin.get("/admin").data.decode()
    assert f"{app.config['INSTITUTION']['short_name']} curriculum" in page


def test_dashboard_survives_a_failing_soma_adapter(app, admin, monkeypatch):
    from biblion.integrations import soma

    class Broken:
        name = "broken"

        def health_check(self):
            raise RuntimeError("down")

    monkeypatch.setattr(soma, "get_adapter", lambda config: Broken())
    response = admin.get("/admin")
    assert response.status_code == 200 and b"SOMA could not be reached" in response.data


def test_undo_and_upload_answer_json(admin, monkeypatch):
    from biblion.curriculum import prospectus as svc

    upload = admin.post("/admin/prospectus", data={"title": "DEMO"}, headers=JSON)
    assert upload.status_code == 400 and upload.get_json()["ok"] is False

    def refuse(**kwargs):
        raise svc.CurriculumWorkflowError("There is no prospectus publish to undo.")

    monkeypatch.setattr(svc, "undo_last_publish", refuse)
    undo = admin.post("/admin/prospectus/undo", headers=JSON)
    assert undo.status_code == 409 and undo.get_json() == {
        "ok": False, "message": "There is no prospectus publish to undo.", "category": "error"}
    plain = admin.post("/admin/prospectus/undo", data={"next": "/admin"})
    assert plain.status_code == 302 and plain.headers["Location"].endswith("/admin")


def test_admin_students_search_across_departments(app, admin, new_student, seeded):
    number = new_student.registration_number
    row = f"<small>{number}</small>".encode()
    assert row in admin.get(f"/admin/students?q={number}").data
    assert row in admin.get(f"/admin/students?q={number}&department={seeded['department_id']}").data
    assert row not in admin.get(f"/admin/students?q={number}&department=2147483647").data
    assert row in admin.get(f"/admin/students?q={number}&programme={seeded['programme_id']}&placement=placed").data
    for query in ("department=abc", "page=-5", "placement=nope", "programme=99999999999999999999"):
        assert admin.get(f"/admin/students?{query}").status_code == 200


def test_admin_audit_log_filters_and_pagination(app, admin, hod, seeded):
    with app.app_context():
        for index in range(55):
            db.session.add(AuditLog(action="demo.filter_check", target_type="Demo", target_label=f"DEMO {index}",
                                    department_id=seeded["department_id"]))
        db.session.commit()
    first = admin.get("/admin/audit-log?action=demo.filter_check").data.decode()
    assert "of 55 entries" in first and "Demo · filter check" in first
    second = admin.get("/admin/audit-log?action=demo.filter_check&page=2").data.decode()
    assert "51–55 of 55" in second
    assert "of 55 entries" in admin.get(
        f"/admin/audit-log?action=demo.filter_check&actor=system&department={seeded['department_id']}").data.decode()
    assert "No entries match" in admin.get("/admin/audit-log?action=demo.filter_check&actor=Electrical").data.decode()
    for query in ("from=2026-02-30", "to=yesterday", "page=0", "department=x", "action=" + "a" * 300):
        assert admin.get(f"/admin/audit-log?{query}").status_code == 200
    # HODs see their department's entries in their own log.
    assert "of 55 entries" in hod.get("/department/audit-log?action=demo.filter_check").data.decode()


@pytest.mark.parametrize("path", [
    "/admin/prospectus/99999999999999999999", "/admin/prospectus/2147483648/file",
    "/admin/students/99999999999999999999", "/admin/prospectus/123456789",
])
def test_admin_bad_ids_are_not_found(admin, path):
    assert admin.get(path).status_code == 404


def test_admin_places_a_student_and_bad_input_is_a_message(app, admin, new_student, seeded):
    student_id = user_id(app, new_student.registration_number)
    assert admin.get(f"/admin/students/{student_id}").status_code == 200
    bad = admin.post(f"/admin/students/{student_id}", data={"programme_id": "x", "module_ids": "abc"})
    assert bad.status_code == 302
    with app.app_context():
        assert db.session.get(User, student_id).programme_id == seeded["programme_id"]
