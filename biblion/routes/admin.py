"""Curriculum Administrator workspace: the prospectus, departments, students and audit log.

Every route here requires the ``admin`` role. The prospectus decides every
module in every department; Heads of Department manage their own modules
between uploads.
"""

from __future__ import annotations

import io
from collections import defaultdict

from flask import Blueprint, Response, abort, current_app, flash, jsonify, redirect, render_template, request, send_file, url_for
from flask_login import current_user, login_required
from sqlalchemy import exists, func

from biblion.audit import record_audit
from biblion.curriculum import prospectus as svc
from biblion.learning.insights import coverage_csv, coverage_rows, coverage_summary
from biblion.curriculum import student_context as academic_context
from biblion.extensions import db
from biblion.files.storage import StorageError, read_file_bytes
from biblion.integrations import soma
from biblion.models import (
    AcademicYear, AuditLog, CurriculumVersion, Department, IntegrationSyncLog, LecturerAssignment,
    LecturerRequest, Module, NtaLevel, Programme, Resource, Semester, User, utcnow,
)
from biblion.routes.department import _render_student_context
from biblion.routes.governance_common import (
    audit_actions, filter_audit, filter_students, guard_ids, int_arg, page_args, paginate, respond,
    unplaced_filter, wants_json,
)

admin_bp = Blueprint("admin", __name__, url_prefix="/admin")


@admin_bp.before_request
@login_required
def require_admin():
    if not current_user.is_admin:
        abort(403)
    guard_ids()


def _active_departments():
    return Department.query.filter_by(is_active=True).order_by(Department.display_order, Department.name).all()


def department_overview():
    """One row per active department: programmes, live modules, people and resources."""
    def grouped(query):
        return {key: count for key, count in query.all()}

    live_modules = (db.session.query(Programme.department_id, func.count(Module.id)).select_from(Module)
                    .join(Semester, Semester.id == Module.semester_id)
                    .join(NtaLevel, NtaLevel.id == Semester.nta_level_id)
                    .join(Programme, Programme.id == NtaLevel.programme_id)
                    .filter(Module.publication_status == "published"))
    taught = exists().where(LecturerAssignment.module_id == Module.id, LecturerAssignment.status == "approved")
    counts = {
        "programmes": grouped(db.session.query(Programme.department_id, func.count(Programme.id))
                              .filter(Programme.is_active.is_(True)).group_by(Programme.department_id)),
        "modules": grouped(live_modules.group_by(Programme.department_id)),
        "no_lecturer": grouped(live_modules.filter(~taught).group_by(Programme.department_id)),
        "resources": grouped(db.session.query(Programme.department_id, func.count(Resource.id)).select_from(Resource)
                             .join(Module, Module.id == Resource.module_id)
                             .join(Semester, Semester.id == Module.semester_id)
                             .join(NtaLevel, NtaLevel.id == Semester.nta_level_id)
                             .join(Programme, Programme.id == NtaLevel.programme_id)
                             .filter(Module.publication_status == "published")
                             .group_by(Programme.department_id)),
        "unplaced": grouped(db.session.query(User.department_id, func.count(User.id))
                            .filter(User.role == "student", User.is_active_account.is_(True), unplaced_filter())
                            .group_by(User.department_id)),
        "requests": grouped(db.session.query(LecturerRequest.department_id, func.count(LecturerRequest.id))
                            .filter(LecturerRequest.status == "pending").group_by(LecturerRequest.department_id)),
    }
    people = defaultdict(dict)
    for department_id, role, count in (db.session.query(User.department_id, User.role, func.count(User.id))
                                       .filter(User.is_active_account.is_(True))
                                       .group_by(User.department_id, User.role).all()):
        people[department_id][role] = count
    heads = {row.department_id: row.full_name for row in
             User.query.filter_by(role="department_head", is_active_account=True).all()}
    rows = []
    for department in _active_departments():
        rows.append({
            "department": department,
            "head": heads.get(department.id),
            "programmes": counts["programmes"].get(department.id, 0),
            "modules": counts["modules"].get(department.id, 0),
            "no_lecturer": counts["no_lecturer"].get(department.id, 0),
            "lecturers": people[department.id].get("lecturer", 0),
            "students": people[department.id].get("student", 0),
            "unplaced": counts["unplaced"].get(department.id, 0),
            "resources": counts["resources"].get(department.id, 0),
            "requests": counts["requests"].get(department.id, 0),
        })
    return rows


def _normal_code(code):
    return " ".join((code or "").upper().split())


def _normal_name(name):
    return " ".join((name or "").lower().split())


def possible_duplicates():
    """Live modules that share a code in one semester but carry different names.

    These are printing errors in the prospectus. They are shown, never changed:
    exact duplicates (same code and same name) are merged automatically by
    ``biblion.curriculum.dedupe``.
    """
    groups = defaultdict(list)
    for module_id, code, name, semester_id in (
            db.session.query(Module.id, Module.code, Module.name, Module.semester_id)
            .filter(Module.publication_status == "published", Module.is_active.is_(True),
                    Module.code.isnot(None), Module.code != "")
            .order_by(Module.id).all()):
        groups[(semester_id, _normal_code(code))].append((module_id, name))
    flagged = [items for items in groups.values() if len({_normal_name(name) for _, name in items}) > 1]
    if not flagged:
        return []
    modules = {module.id: module for module in Module.query.filter(
        Module.id.in_([module_id for items in flagged for module_id, _ in items])).all()}
    result = []
    for items in flagged:
        first = modules[items[0][0]]
        semester = first.semester
        level = semester.nta_level
        programme = level.programme
        result.append({
            "code": _normal_code(first.code),
            "department": programme.department.name if programme.department else "",
            "programme": programme.name,
            "level": level,
            "semester": semester,
            "modules": [modules[module_id] for module_id, _ in items],
        })
    result.sort(key=lambda row: (row["department"], row["programme"], row["level"].level_number,
                                 row["semester"].semester_number, row["code"]))
    return result


@admin_bp.route("")
@admin_bp.route("/dashboard")
def dashboard():
    adapter = soma.get_adapter(current_app.config)
    try:
        soma_health = adapter.health_check()
    except Exception:  # an optional integration must never break the dashboard
        current_app.logger.exception("SOMA health check failed")
        soma_health = {"status": "unavailable", "message": "SOMA could not be reached."}
    live = svc.live_version()
    latest = CurriculumVersion.query.order_by(CurriculumVersion.created_at.desc(), CurriculumVersion.id.desc()).first()
    overview = department_overview()
    return render_template(
        "admin/dashboard.html",
        live=live,
        stopped=latest if latest is not None and latest.status == "failed" else None,
        overview=overview,
        totals={key: sum(row[key] for row in overview)
                for key in ("programmes", "modules", "no_lecturer", "lecturers", "students", "unplaced",
                            "resources", "requests")},
        duplicates=possible_duplicates(),
        versions=CurriculumVersion.query.order_by(CurriculumVersion.created_at.desc(),
                                                  CurriculumVersion.id.desc()).limit(6).all(),
        soma_health=soma_health,
        soma_adapter=adapter.name,
        coverage={row["id"]: row for row in coverage_summary(by="department")},
    )


@admin_bp.route("/coverage.csv")
def coverage_export():
    """Every live module in every department, as CSV."""
    body = coverage_csv(coverage_rows(), level_name=current_app.config["INSTITUTION"]["level_name"],
                        include_department=True)
    record_audit("coverage_exported", "institution", target_label="All departments")
    db.session.commit()
    filename = f"all-departments-module-coverage-{utcnow().date().isoformat()}.csv"
    return Response(body, mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Prospectus: the source of truth for every module
# ---------------------------------------------------------------------------

@admin_bp.route("/prospectus", methods=["GET", "POST"])
def prospectus():
    if request.method == "POST":
        try:
            version = svc.publish_upload(
                request.files.get("file"), title=request.form.get("title"),
                academic_year_label=request.form.get("academic_year_label"), user=current_user,
                allow_large_change=bool(request.form.get("allow_large_change")),
            )
            db.session.commit()
        except svc.CurriculumWorkflowError as error:
            db.session.rollback()
            if wants_json():
                return jsonify(ok=False, message=str(error)), 400
            flash(str(error), "error")
            return redirect(url_for("admin.prospectus"))
        published = version.status == "published"
        message = ("Prospectus published. Every module now follows it." if published
                   else "Nothing was published. Fix the problems listed and upload again.")
        flash(message, "success" if published else "error")
        target = url_for("admin.prospectus_result", version_id=version.id)
        if wants_json():
            return jsonify(ok=published, message=message, redirect=target)
        return redirect(target)
    page = paginate(CurriculumVersion.query.order_by(CurriculumVersion.created_at.desc(),
                                                     CurriculumVersion.id.desc()), 20)
    return render_template("admin/prospectus.html", live=svc.live_version(), page=page, versions=page.items,
                           page_args={})


@admin_bp.route("/prospectus/<int:version_id>")
def prospectus_result(version_id):
    version = db.get_or_404(CurriculumVersion, version_id)
    report = version.allocation_report
    changes = [item for item in report.get("modules", []) if item.get("outcome") != "new"]
    return render_template("admin/prospectus_result.html", version=version, report=report, changes=changes,
                           outline=svc.version_outline(version), notes=svc.grouped_notes(version),
                           live=svc.live_version())


@admin_bp.route("/prospectus/undo", methods=["POST"])
def prospectus_undo():
    fallback = url_for("admin.prospectus")
    try:
        version = svc.undo_last_publish(user=current_user)
        db.session.commit()
    except svc.CurriculumWorkflowError as error:
        db.session.rollback()
        return respond(str(error), "error", fallback=fallback, ok=False)
    return respond(f"Undone. “{version.label}” is no longer live.", fallback=fallback)


@admin_bp.route("/prospectus/<int:version_id>/file")
def prospectus_file(version_id):
    document = db.get_or_404(CurriculumVersion, version_id).prospectus_document
    if document is None:
        abort(404)
    try:
        content = read_file_bytes(document.stored_filename)
    except FileNotFoundError:
        abort(404)
    except StorageError:
        abort(503)
    response = send_file(io.BytesIO(content), mimetype=document.mime_type or "application/octet-stream",
                         as_attachment=True, download_name=document.original_filename)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.cache_control.private = True
    return response


# ---------------------------------------------------------------------------
# Students in every department (until SOMA is connected)
# ---------------------------------------------------------------------------

def _student(user_id):
    return User.query.filter_by(id=user_id, role="student").first_or_404()


def _all_programmes():
    return (Programme.query.filter_by(is_active=True)
            .order_by(Programme.department_id, Programme.display_order, Programme.name).all())


@admin_bp.route("/students")
def students():
    base = User.query.filter_by(role="student")
    department_id = int_arg("department")
    query, filters = filter_students(base)
    if department_id:
        query = query.filter(User.department_id == department_id)
    filters["department"] = department_id
    page = paginate(query.order_by(User.full_name, User.id), 50)
    return render_template("department/students.html", area="admin", department=None, page=page,
                           students=page.items, filters=filters, page_args=page_args(filters),
                           programmes=_all_programmes(), departments=_active_departments(),
                           total=base.count(), unplaced=base.filter(unplaced_filter()).count())


@admin_bp.route("/students/<int:user_id>", methods=["GET", "POST"])
def student_context(user_id):
    student = _student(user_id)
    if request.method == "POST":
        try:
            academic_context.set_internal_context(
                student,
                programme_id=int_arg("programme_id", source=request.form),
                level_id=int_arg("nta_level_id", source=request.form),
                semester_id=int_arg("semester_id", source=request.form),
                academic_year_id=int_arg("academic_year_id", source=request.form),
                module_ids=[int(v) for v in request.form.getlist("module_ids") if v.isdigit() and len(v) < 10],
                actor=current_user,
            )
            db.session.commit()
            flash(f"Placement for {student.full_name} saved.", "success")
        except academic_context.AcademicContextError as error:
            db.session.rollback()
            flash(str(error), "error")
        return redirect(url_for("admin.student_context", user_id=user_id))
    return _render_student_context(
        "admin", student, programmes=_all_programmes(),
        academic_years=AcademicYear.query.order_by(AcademicYear.department_id, AcademicYear.label.desc()).all(),
    )


@admin_bp.route("/students/<int:user_id>/soma-sync", methods=["POST"])
def student_soma_sync(user_id):
    student = _student(user_id)
    result = academic_context.sync_from_soma(student, triggered_by=current_user)
    db.session.commit()
    flash(result["message"], "success" if result["ok"] else "warning")
    return redirect(url_for("admin.student_context", user_id=user_id))


@admin_bp.route("/audit-log")
def audit_log():
    query, filters = filter_audit(AuditLog.query)
    department_id = int_arg("department")
    if department_id:
        query = query.filter(AuditLog.department_id == department_id)
    filters["department"] = department_id
    page = paginate(query, 50)
    return render_template("department/audit_log.html", area="admin", department=None, page=page,
                           audit_logs=page.items, filters=filters, page_args=page_args(filters),
                           actions=audit_actions(AuditLog.query), departments=_active_departments())
