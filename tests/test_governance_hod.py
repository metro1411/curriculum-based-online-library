"""Head of Department workspace: action queue, filters, JSON actions and scoping."""

import itertools

import pytest

from conftest import db, user_id
from biblion.models import (
    AcademicYear, AuditLog, Department, LecturerAssignment, Module, NtaLevel, Programme,
    Semester, User,
)

_codes = itertools.count(1)
JSON = {"Accept": "application/json"}


def _code(prefix="GOV"):
    return f"{prefix} {next(_codes):05d}"


def _module(seeded, *, code=None, name="DEMO Governance Module", status="published"):
    year = AcademicYear.query.filter_by(department_id=seeded["department_id"], is_current=True).one()
    module = Module(semester_id=seeded["semester_id"], academic_year_id=year.id, code=code or _code(),
                    name=name, module_type="core", publication_status=status,
                    is_active=status == "published", provenance="hod_manual")
    db.session.add(module)
    db.session.commit()
    return module


@pytest.fixture(scope="module")
def other_department(app):
    """A second, hidden DEMO department with one programme, level, semester, module and student."""
    with app.app_context():
        department = Department.query.filter_by(slug="demo-other-governance").first()
        if department is None:
            department = Department(name="DEMO Other Governance Department", slug="demo-other-governance",
                                    is_active=False)
            db.session.add(department)
            db.session.flush()
            programme = Programme(department_id=department.id, name="DEMO Other Programme",
                                  slug="demo-other-programme", is_active=True)
            db.session.add(programme)
            db.session.flush()
            level = NtaLevel(programme_id=programme.id, level_number=4, is_active=True)
            db.session.add(level)
            db.session.flush()
            semester = Semester(nta_level_id=level.id, semester_number=1, is_active=True)
            db.session.add(semester)
            db.session.flush()
            year = AcademicYear(department_id=department.id, label="2025/2026", is_current=True)
            db.session.add(year)
            db.session.flush()
            module = Module(semester_id=semester.id, academic_year_id=year.id, code="DEMO 09001",
                            name="DEMO Other Module", publication_status="published", is_active=True)
            student = User(full_name="DEMO Other Student", email="other.student@example.test",
                           registration_number="24099991", role="student", department_id=department.id)
            student.set_password("OtherStudent@123")
            db.session.add_all([module, student])
            db.session.flush()
            lecturer = User(full_name="DEMO Other Lecturer", email="other.lecturer@example.test",
                            registration_number="14099991", role="lecturer", department_id=department.id)
            lecturer.set_password("OtherLecturer@123")
            db.session.add(lecturer)
            db.session.flush()
            db.session.add(LecturerAssignment(lecturer_id=lecturer.id, module_id=module.id, status="pending"))
            db.session.commit()
        programme = Programme.query.filter_by(department_id=department.id).one()
        level = NtaLevel.query.filter_by(programme_id=programme.id).one()
        module = Module.query.filter_by(code="DEMO 09001").one()
        return {
            "department_id": department.id, "programme_id": programme.id, "level_id": level.id,
            "semester_id": Semester.query.filter_by(nta_level_id=level.id).one().id,
            "year_id": AcademicYear.query.filter_by(department_id=department.id).one().id,
            "module_id": module.id,
            "student_id": User.query.filter_by(email="other.student@example.test").one().id,
            "lecturer_id": User.query.filter_by(email="other.lecturer@example.test").one().id,
            "claim_id": LecturerAssignment.query.filter_by(module_id=module.id).one().id,
        }


# ---------------------------------------------------------------- dashboard


def test_dashboard_is_an_action_queue(app, hod, register_lecturer, approved_lecturer, hod_module_id):
    number, _ = register_lecturer()
    approved_lecturer.post("/lecturer/workspace", data={"action": "claim", "module_id": hod_module_id})
    page = hod.get("/department").data.decode()
    assert "Waiting for you" in page and f"Lecturer {number}" in page
    assert "wants to teach" in page and "Department health" in page
    assert "Modules with no lecturer" in page and "Students without placement" in page


def test_lecturer_approval_answers_json_and_refuses_twice(app, hod, register_lecturer):
    number, _ = register_lecturer()
    lecturer_id = user_id(app, number)
    first = hod.post(f"/department/lecturer-requests/{lecturer_id}/approve", headers=JSON)
    assert first.status_code == 200 and first.get_json()["ok"] is True
    again = hod.post(f"/department/lecturer-requests/{lecturer_id}/approve", headers=JSON)
    assert again.status_code == 409 and again.get_json()["ok"] is False
    rejected = hod.post(f"/department/lecturer-requests/{lecturer_id}/reject", headers=JSON)
    assert rejected.status_code == 409
    with app.app_context():
        assert db.session.get(User, lecturer_id).is_active_account


def test_plain_form_actions_follow_local_next_only(app, hod, register_lecturer):
    number, _ = register_lecturer()
    response = hod.post(f"/department/lecturer-requests/{user_id(app, number)}/reject",
                        data={"next": "/department"})
    assert response.status_code == 302 and response.headers["Location"].endswith("/department")
    number, _ = register_lecturer()
    response = hod.post(f"/department/lecturer-requests/{user_id(app, number)}/reject",
                        data={"next": "//evil.example/steal"})
    assert response.headers["Location"].endswith("/department/lecturer-requests")


def test_claim_approve_and_reject_answer_json(app, hod, approved_lecturer, hod_module_id):
    approved_lecturer.post("/lecturer/workspace", data={"action": "claim", "module_id": hod_module_id})
    with app.app_context():
        claim_id = LecturerAssignment.query.filter_by(lecturer_id=approved_lecturer.user_id,
                                                      module_id=hod_module_id).one().id
    approved = hod.post(f"/department/module-claims/{claim_id}/approve", headers=JSON).get_json()
    assert approved["ok"] and approved["status_label"] == "Approved"
    assert hod.post(f"/department/module-claims/{claim_id}/approve", headers=JSON).status_code == 409
    rejected = hod.post(f"/department/module-claims/{claim_id}/reject", data={"reason": "Not your module"},
                        headers=JSON).get_json()
    assert rejected["ok"]
    with app.app_context():
        claim = db.session.get(LecturerAssignment, claim_id)
        assert claim.status == "rejected" and claim.rejection_reason == "Not your module"


# ---------------------------------------------------------------- curriculum


def test_curriculum_filters_find_modules(app, hod, seeded):
    with app.app_context():
        module = _module(seeded, name="DEMO Searchable Turbine Module")
        code, level_number = module.code, module.semester.nta_level.level_number
        semester_number = module.semester.semester_number
    assert b"DEMO Searchable Turbine" in hod.get("/department/curriculum?q=turbine").data
    assert b"DEMO Searchable Turbine" in hod.get(f"/department/curriculum?q={code}").data
    narrowed = hod.get(f"/department/curriculum?q=turbine&programme={seeded['programme_id']}"
                       f"&level={level_number}&semester={semester_number}&type=core&gap=no_lecturer"
                       "&gap=no_resources").data
    assert b"DEMO Searchable Turbine" in narrowed
    assert b"DEMO Searchable Turbine" not in hod.get("/department/curriculum?q=turbine&type=elective").data
    assert b"DEMO Searchable Turbine" not in hod.get("/department/curriculum?q=turbine&status=archived").data


def test_curriculum_shows_who_teaches_each_module(app, hod, seeded, approved_lecturer):
    with app.app_context():
        module = _module(seeded, name="DEMO Taught Module")
        code = module.code
        db.session.add(LecturerAssignment(lecturer_id=approved_lecturer.user_id, module_id=module.id,
                                          status="approved"))
        db.session.commit()
        name = db.session.get(User, approved_lecturer.user_id).full_name
    page = hod.get(f"/department/curriculum?q={code}").data.decode()
    assert "DEMO Taught Module" in page and name in page
    gaps = hod.get(f"/department/curriculum?q={code}&gap=no_lecturer").data.decode()
    assert "No modules match" in gaps


@pytest.mark.parametrize("query", [
    "level=abc&semester=9&programme=-4&year=x&type=bogus&status=weird&gap=zzz",
    "page=0", "page=999999", "page=-3", "programme=99999999999999999999", "q=" + "x" * 500,
])
def test_curriculum_never_fails_on_bad_filters(hod, query):
    assert hod.get(f"/department/curriculum?{query}").status_code == 200


def test_curriculum_groups_and_paginates(hod):
    page = hod.get("/department/curriculum").data.decode()
    assert "gov-group" in page and "gov-sem__title" in page
    assert hod.get("/department/curriculum?page=2").status_code == 200


def test_archive_inline_answers_json(app, hod, seeded):
    with app.app_context():
        module_id = _module(seeded).id
    response = hod.post(f"/department/curriculum/modules/{module_id}/archive", headers=JSON)
    assert response.status_code == 200 and response.get_json()["status_label"] == "Archived"
    assert hod.post(f"/department/curriculum/modules/{module_id}/archive", headers=JSON).status_code == 409
    with app.app_context():
        assert db.session.get(Module, module_id).publication_status == "archived"


def test_add_module_keeps_duplicate_check_and_form_values(app, hod, seeded):
    with app.app_context():
        existing = _module(seeded)
        code, year_id = existing.code, existing.academic_year_id
        before = Module.query.count()
    response = hod.post("/department/curriculum", data={
        "action": "module", "name": "DEMO Second Copy", "code": code.lower(), "module_type": "core",
        "academic_year_id": year_id, "programme_id": seeded["programme_id"],
        "nta_level_id": seeded["level_id"], "semester_id": seeded["semester_id"],
    })
    assert response.status_code == 400
    page = response.data.decode()
    assert "already used by" in page and 'value="DEMO Second Copy"' in page and "<details" in page
    with app.app_context():
        assert Module.query.count() == before


@pytest.mark.parametrize("data", [
    {"action": "module"},
    {"action": "module", "name": "DEMO X", "code": "!!", "academic_year_id": "abc", "programme_id": "1e9",
     "nta_level_id": "-1", "semester_id": "99999999999999999999"},
    {"action": "academic_year", "label": "2026/2028"},
    {"action": "academic_year"},
])
def test_curriculum_post_rejects_bad_input_without_error(hod, data):
    assert hod.post("/department/curriculum", data=data).status_code == 400


def test_unknown_curriculum_action_redirects(hod):
    assert hod.post("/department/curriculum", data={"action": "explode"}).status_code == 302


def test_edit_module_refuses_duplicate_code(app, hod, seeded):
    with app.app_context():
        first, second = _module(seeded), _module(seeded)
        first_code, second_id = first.code, second.id
    response = hod.post(f"/department/curriculum/modules/{second_id}/edit", data={
        "name": "DEMO Clash", "code": first_code, "module_type": "core", "publication_status": "published"})
    assert response.status_code == 400 and b"already used by" in response.data
    bad = hod.post(f"/department/curriculum/modules/{second_id}/edit", data={"publication_status": "gone"})
    assert bad.status_code == 400
    with app.app_context():
        assert db.session.get(Module, second_id).name == "DEMO Governance Module"


# ---------------------------------------------------------------- people


def test_lecturer_directory_filters_and_actions(app, hod, approved_lecturer):
    lecturer_id = approved_lecturer.user_id
    number = approved_lecturer.credentials[0]
    row = f"{number} · ".encode()
    assert row in hod.get(f"/department/lecturers?q={number}").data
    assert row in hod.get(f"/department/lecturers?q={number}&status=active").data
    assert row not in hod.get(f"/department/lecturers?q={number}&status=inactive").data
    assert hod.post(f"/department/lecturers/{lecturer_id}/deactivate", headers=JSON).get_json()["ok"]
    assert hod.post(f"/department/lecturers/{lecturer_id}/deactivate", headers=JSON).status_code == 409
    assert row in hod.get(f"/department/lecturers?q={number}&status=inactive").data
    assert hod.post(f"/department/lecturers/{lecturer_id}/reactivate", headers=JSON).get_json()["ok"]
    for query in ("status=bogus", "page=abc", "page=50000"):
        assert hod.get(f"/department/lecturers?{query}").status_code == 200


def test_request_and_claim_queues_have_status_tabs(hod, register_lecturer):
    number, _ = register_lecturer()
    row = f"{number} · ".encode()
    assert row in hod.get(f"/department/lecturer-requests?status=pending&q={number}").data
    assert row not in hod.get(f"/department/lecturer-requests?status=approved&q={number}").data
    assert row in hod.get(f"/department/lecturer-requests?status=all&q={number}").data
    for query in ("status=pending", "status=approved", "status=rejected", "status=all", "status=x&q=zz"):
        assert hod.get(f"/department/module-claims?{query}").status_code == 200


def test_students_filter_by_placement(app, hod, new_student):
    number = new_student.registration_number
    row = f"<small>{number}</small>".encode()
    assert row in hod.get(f"/department/students?q={number}").data
    assert row in hod.get(f"/department/students?q={number}&placement=placed").data
    assert row not in hod.get(f"/department/students?q={number}&placement=unplaced").data
    assert hod.get("/department/students?programme=abc&placement=zz&page=-1").status_code == 200


def test_audit_log_filters(app, hod, seeded):
    with app.app_context():
        module_id = _module(seeded).id
    hod.post(f"/department/curriculum/modules/{module_id}/archive")
    filtered = hod.get("/department/audit-log?action=module.archived&actor=Electrical").data.decode()
    assert "Module · archived" in filtered
    assert "No entries match" in hod.get("/department/audit-log?actor=nobody-at-all").data.decode()
    assert "No entries match" in hod.get("/department/audit-log?from=2001-01-01&to=2001-01-02").data.decode()
    assert hod.get("/department/audit-log?from=not-a-date&to=2026-13-45&page=x").status_code == 200
    assert hod.get("/department/audit-log?actor=system").status_code == 200


# ---------------------------------------------------------------- scoping and robustness


def test_other_departments_rows_are_not_found(app, hod, other_department):
    ids = other_department
    assert hod.get(f"/department/curriculum/modules/{ids['module_id']}/edit").status_code == 404
    assert hod.post(f"/department/curriculum/modules/{ids['module_id']}/archive").status_code == 404
    assert hod.post(f"/department/module-claims/{ids['claim_id']}/approve").status_code == 404
    assert hod.post(f"/department/module-claims/{ids['claim_id']}/reject").status_code == 404
    assert hod.get(f"/department/students/{ids['student_id']}").status_code == 404
    assert hod.post(f"/department/students/{ids['student_id']}/soma-sync").status_code == 404
    assert hod.post(f"/department/lecturers/{ids['lecturer_id']}/deactivate").status_code == 404
    assert hod.post(f"/department/curriculum/years/{ids['year_id']}/current").status_code == 404
    assert b"DEMO Other Module" not in hod.get("/department/curriculum?q=DEMO&status=all").data
    with app.app_context():
        assert db.session.get(Module, ids["module_id"]).publication_status == "published"


def test_hod_cannot_place_a_student_in_another_department(app, hod, new_student, other_department):
    student_id = user_id(app, new_student.registration_number)
    ids = other_department
    hod.post(f"/department/students/{student_id}", data={
        "programme_id": ids["programme_id"], "nta_level_id": ids["level_id"],
        "semester_id": ids["semester_id"], "academic_year_id": ids["year_id"]})
    with app.app_context():
        student = db.session.get(User, student_id)
        assert student.programme_id != ids["programme_id"]
        assert student.department_id != ids["department_id"]


@pytest.mark.parametrize("path", [
    "/department/students/99999999999999999999",
    "/department/students/2147483648",
    "/department/curriculum/modules/99999999999999/edit",
    "/department/module-claims/0/approve",
])
def test_out_of_range_ids_are_not_found(hod, path):
    response = hod.post(path) if path.endswith("approve") else hod.get(path)
    assert response.status_code == 404


def test_bad_placement_input_is_a_message_not_an_error(app, hod, new_student):
    student_id = user_id(app, new_student.registration_number)
    response = hod.post(f"/department/students/{student_id}", data={
        "programme_id": "abc", "nta_level_id": "99999999999999999999", "module_ids": ["x", "99999999999"]})
    assert response.status_code == 302
    with app.app_context():
        assert AuditLog.query.filter_by(action="student_context.updated", target_id=str(student_id)).count() == 0
