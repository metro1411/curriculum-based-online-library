"""Coverage view and CSV exports for Heads of Department and the Curriculum Administrator."""

import csv
import io

import pytest
from sqlalchemy import event

from biblion.learning.insights import coverage_csv, coverage_rows, coverage_summary, csv_safe
from biblion.models import Department, Module, NtaLevel, Programme, Semester
from biblion.extensions import db


def _rows(response):
    text = response.get_data(as_text=True)
    assert text.startswith("﻿")
    return list(csv.reader(io.StringIO(text.lstrip("﻿"))))


@pytest.fixture
def other_department(app):
    """A second department with one live module; removed again afterwards."""
    with app.app_context():
        department = Department(name="Analytics Other Dept", slug="analytics-other-dept", is_active=True)
        programme = Programme(department=department, name="Other Programme", slug="other-programme", is_active=True)
        level = NtaLevel(programme=programme, level_number=6, is_active=True)
        semester = Semester(nta_level=level, semester_number=1, is_active=True)
        module = Module(semester=semester, code="OTH 601", name="Elsewhere Module Only",
                        publication_status="published", is_active=True)
        db.session.add_all([department, programme, level, semester, module])
        db.session.commit()
        department_id = department.id
    yield department_id
    with app.app_context():
        db.session.delete(db.session.get(Department, department_id))
        db.session.commit()


@pytest.mark.parametrize("value, expected", [
    ("=SUM(A1:A9)", "'=SUM(A1:A9)"),
    ("+255 700", "'+255 700"),
    ("-2+3", "'-2+3"),
    ("@cmd", "'@cmd"),
    ("\t=1", "'\t=1"),
    ("Circuit Theory", "Circuit Theory"),
    ("a=b", "a=b"),
    (12, 12),
    (None, ""),
])
def test_csv_safe_neutralises_formulas(value, expected):
    assert csv_safe(value) == expected


def test_hod_export_is_scoped_to_their_department(app, hod, hod_module_id, other_department):
    response = hod.get("/department/coverage.csv")
    assert response.status_code == 200
    assert response.mimetype == "text/csv"
    assert "attachment" in response.headers["Content-Disposition"]
    rows = _rows(response)
    assert rows[0] == ["Module code", "Module name", "Programme", "Level", "Semester", "Lecturers",
                       "Resources", "Last update"]
    with app.app_context():
        module = db.session.get(Module, hod_module_id)
        code, name = module.code, module.name
    body = {tuple(row[:2]) for row in rows[1:]}
    assert (code, name) in body
    assert not any("Elsewhere Module Only" in cell for row in rows for cell in row)
    mine = next(row for row in rows if row[0] == code)
    assert mine[3].startswith(app.config["INSTITUTION"]["level_name"] + " ")
    assert mine[4].startswith("Semester ")
    assert mine[6] == "0"


def test_hod_export_escapes_formula_cells(app, hod, hod_module_id):
    with app.app_context():
        module = db.session.get(Module, hod_module_id)
        module.name = '=HYPERLINK("http://example.test","x")'
        db.session.commit()
    rows = _rows(hod.get("/department/coverage.csv"))
    names = [row[1] for row in rows[1:]]
    assert "'=HYPERLINK(\"http://example.test\",\"x\")" in names
    assert not any(name.startswith("=") for name in names)


def test_admin_export_covers_every_department(app, admin, other_department):
    response = admin.get("/admin/coverage.csv")
    assert response.status_code == 200
    rows = _rows(response)
    assert rows[0][0] == "Department" and rows[0][1] == "Module code"
    departments = {row[0] for row in rows[1:]}
    assert "Analytics Other Dept" in departments
    assert len(departments) >= 2


def test_exports_are_role_protected(student, lecturer, hod):
    assert student.get("/department/coverage.csv").status_code == 403
    assert lecturer.get("/department/coverage.csv").status_code == 403
    assert hod.get("/admin/coverage.csv").status_code == 403
    assert lecturer.get("/admin/coverage.csv").status_code == 403


def test_dashboards_show_coverage_and_export_links(hod, admin):
    page = hod.get("/department/dashboard").get_data(as_text=True)
    assert "Coverage by programme" in page and "/department/coverage.csv" in page
    assert "Department health" in page
    page = admin.get("/admin/dashboard").get_data(as_text=True)
    assert "/admin/coverage.csv" in page and "With a lecturer" in page and "Not placed" in page


def test_coverage_summary_counts_match_rows(app, seeded):
    with app.app_context():
        department_id = seeded["department_id"]
        summary = coverage_summary(department_id=department_id)
        rows = coverage_rows(department_id=department_id)
        assert sum(item["modules"] for item in summary) == len(rows)
        assert sum(item["with_files"] for item in summary) == sum(1 for row in rows if row["resources"])
        assert sum(item["with_lecturer"] for item in summary) == sum(1 for row in rows if row["lecturers"])


def test_coverage_queries_do_not_grow_with_module_count(app):
    """Grouped counts: a fixed handful of queries however many modules exist."""
    with app.app_context():
        statements = []

        def count(*_args, **_kwargs):
            statements.append(1)

        engine = db.engine
        event.listen(engine, "before_cursor_execute", count)
        try:
            rows = coverage_rows()
            used_rows = len(statements)
            statements.clear()
            coverage_summary(by="department")
            used_summary = len(statements)
            text = coverage_csv(rows, level_name="NTA Level", include_department=True)
        finally:
            event.remove(engine, "before_cursor_execute", count)
        assert len(rows) > 0
        assert used_rows <= 4
        assert used_summary <= 2
        assert text.count("\r\n") == len(rows) + 1
