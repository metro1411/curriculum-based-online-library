"""Head of Department workspace: action queue, curriculum, lecturers, students and audit log.

Everything is scoped to the signed-in HOD's own department. Rows from other
departments answer 404, never 403, so their ids are not even confirmed.
"""

from __future__ import annotations

import re
from collections import defaultdict

from flask import Blueprint, Response, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required
from sqlalchemy import case, exists, func

from biblion.audit import record_audit
from biblion.integrations import webhooks
from biblion.curriculum import prospectus as svc
from biblion.curriculum import student_context as academic_context
from biblion.extensions import db
from biblion.messaging.notifications import notify
from biblion.learning.insights import coverage_csv, coverage_rows, coverage_summary
from biblion.models import (
    AcademicQuestion, AcademicYear, AuditLog, IntegrationSyncLog, LecturerAssignment, LecturerRequest,
    Module, NtaLevel, Programme, Resource, Semester, StudentModuleRegistration, Topic, User, utcnow,
)
from biblion.routes.governance_common import (
    audit_actions, choice_arg, filter_audit, filter_students, guard_ids, int_arg, page_args, paginate,
    respond, text_arg, unplaced_filter,
)

department_bp = Blueprint("department", __name__, url_prefix="/department")
MODULE_TYPES = (("core", "Core Module"), ("fundamental", "Fundamental Module"),
                ("elective", "Elective Module"), ("general_studies", "General Studies Module"))
MODULE_STATUSES = ("draft", "published", "archived")
CODE_PATTERN = re.compile(r"[A-Z0-9][A-Z0-9 ./-]{1,29}")
MODULES_PER_PAGE = 80


@department_bp.before_request
@login_required
def require_department_head():
    if not current_user.is_department_head:
        abort(403)
    guard_ids()


def _department():
    if current_user.department is None:
        abort(403)
    return current_user.department


def _modules_query():
    return (Module.query.join(Semester).join(NtaLevel).join(Programme)
            .filter(Programme.department_id == _department().id))


def _department_module(module_id):
    return _modules_query().filter(Module.id == module_id).first_or_404()


def _request_or_404(user_id):
    return LecturerRequest.query.filter_by(user_id=user_id, department_id=_department().id).first_or_404()


def _department_lecturer(user_id):
    return User.query.filter_by(id=user_id, department_id=_department().id, role="lecturer").first_or_404()


def _department_claim(claim_id):
    return (LecturerAssignment.query.join(Module).join(Semester).join(NtaLevel).join(Programme)
            .filter(LecturerAssignment.id == claim_id, Programme.department_id == _department().id)
            .first_or_404())


def _department_student(user_id):
    return User.query.filter_by(id=user_id, role="student", department_id=_department().id).first_or_404()


def _has_lecturer():
    return exists().where(LecturerAssignment.module_id == Module.id, LecturerAssignment.status == "approved")


def _has_resource():
    return exists().where(Resource.module_id == Module.id)


def _live(query):
    return query.filter(Module.publication_status == "published")


def _pending_claims_query():
    return (LecturerAssignment.query.join(Module).join(Semester).join(NtaLevel).join(Programme)
            .filter(Programme.department_id == _department().id, LecturerAssignment.status == "pending"))


# ---------------------------------------------------------------------------
# Overview: an action queue first, then department health
# ---------------------------------------------------------------------------

@department_bp.route("")
@department_bp.route("/dashboard")
def dashboard():
    department = _department()
    pending_requests = (LecturerRequest.query.filter_by(department_id=department.id, status="pending")
                        .order_by(LecturerRequest.created_at.asc()).all())
    claims_query = _pending_claims_query()
    live_modules = _live(_modules_query())
    students = User.query.filter_by(role="student", department_id=department.id, is_active_account=True)
    module_ids = live_modules.with_entities(Module.id).scalar_subquery()
    health = {
        "modules": live_modules.count(),
        "no_lecturer": live_modules.filter(~_has_lecturer()).count(),
        "no_resources": live_modules.filter(~_has_resource()).count(),
        "students": students.count(),
        "unplaced": students.filter(unplaced_filter()).count(),
        "lecturers": User.query.filter_by(role="lecturer", department_id=department.id,
                                          is_active_account=True).count(),
        "resources": Resource.query.filter(Resource.module_id.in_(module_ids)).count(),
    }
    topics = (db.session.query(func.coalesce(Topic.title, AcademicQuestion.subject), func.count(AcademicQuestion.id))
              .select_from(AcademicQuestion).outerjoin(Topic, Topic.id == AcademicQuestion.topic_id)
              .filter(AcademicQuestion.module_id.in_(module_ids))
              .group_by(func.coalesce(Topic.title, AcademicQuestion.subject))
              .having(func.count(AcademicQuestion.id) > 1)
              .order_by(func.count(AcademicQuestion.id).desc()).limit(5).all())
    return render_template(
        "department/dashboard.html",
        department=department,
        pending_requests=pending_requests,
        pending_claims=claims_query.order_by(LecturerAssignment.created_at.asc()).limit(25).all(),
        pending_claim_total=claims_query.count(),
        health=health,
        topics=topics,
        recent=(AuditLog.query.filter_by(department_id=department.id)
                .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(8).all()),
        current_year=AcademicYear.query.filter_by(department_id=department.id, is_current=True).first(),
        live=svc.live_version(),
        coverage=coverage_summary(department_id=department.id, by="programme"),
    )


@department_bp.route("/coverage.csv")
def coverage_export():
    """Every live module in the HOD's own department, as CSV."""
    department = _department()
    body = coverage_csv(coverage_rows(department_id=department.id),
                        level_name=current_app.config["INSTITUTION"]["level_name"])
    record_audit("coverage_exported", "department", target_id=department.id, target_label=department.name,
                 department_id=department.id)
    db.session.commit()
    filename = f"{department.slug}-module-coverage-{utcnow().date().isoformat()}.csv"
    return Response(body, mimetype="text/csv", headers={
        "Content-Disposition": f'attachment; filename="{filename}"', "Cache-Control": "no-store"})


# ---------------------------------------------------------------------------
# Lecturer registrations
# ---------------------------------------------------------------------------

REQUEST_STATUSES = ("pending", "approved", "rejected", "all")


@department_bp.route("/lecturer-requests")
def lecturer_requests():
    department = _department()
    base = LecturerRequest.query.filter_by(department_id=department.id)
    counts = dict(base.with_entities(LecturerRequest.status, func.count()).group_by(LecturerRequest.status).all())
    status = choice_arg("status", REQUEST_STATUSES, "pending" if counts.get("pending") else "all")
    query = base if status == "all" else base.filter(LecturerRequest.status == status)
    q = text_arg("q")
    if q:
        like = f"%{q}%"
        query = query.join(User, User.id == LecturerRequest.user_id).filter(db.or_(
            User.full_name.ilike(like), User.email.ilike(like), User.registration_number.ilike(like)))
    filters = {"status": status, "q": q}
    page = paginate(query.order_by(case((LecturerRequest.status == "pending", 0), else_=1),
                                   LecturerRequest.created_at.asc()), 25)
    return render_template("department/lecturer_requests.html", department=department, page=page,
                           lecturer_requests=page.items, counts=counts, filters=filters,
                           page_args=page_args(filters))


@department_bp.route("/lecturer-requests/<int:user_id>/approve", methods=["POST"])
def approve_lecturer(user_id):
    item = _request_or_404(user_id)
    fallback = url_for("department.lecturer_requests")
    if item.status != "pending":
        return respond("This lecturer request has already been reviewed.", "warning", fallback=fallback, ok=False)

    user = item.user
    user.account_status = "active"
    user.is_active_account = True
    user.deactivated_at = None
    user.deactivated_by_id = None
    item.status = "approved"
    item.reviewed_by_id = current_user.id
    item.reviewed_at = utcnow()

    # Older forms could tick modules while approving; a valid department
    # module ticked here is still treated as an approved claim.
    selected = {int(value) for value in request.form.getlist("module_ids") if value.isdigit() and len(value) < 10}
    if selected:
        for module in _modules_query().filter(Module.id.in_(selected)).all():
            assignment = LecturerAssignment.query.filter_by(lecturer_id=user.id, module_id=module.id).first()
            if assignment is None:
                assignment = LecturerAssignment(lecturer_id=user.id, module_id=module.id)
                db.session.add(assignment)
            assignment.status = "approved"
            assignment.reviewed_by_id = current_user.id
            assignment.reviewed_at = utcnow()

    notify(user, "lecturer_approved", "Your lecturer account is approved",
           "You can now sign in, review the published curriculum and claim the modules you teach.",
           target_url="/lecturer/workspace")
    record_audit("lecturer.approved", "User", target_id=user.id, target_label=user.full_name,
                 department_id=item.department_id)
    db.session.commit()
    return respond(f"{user.full_name} is now an approved lecturer.", fallback=fallback, status_label="Approved")


@department_bp.route("/lecturer-requests/<int:user_id>/reject", methods=["POST"])
def reject_lecturer(user_id):
    item = _request_or_404(user_id)
    fallback = url_for("department.lecturer_requests")
    if item.status != "pending":
        return respond("This lecturer request has already been reviewed.", "warning", fallback=fallback, ok=False)
    item.status = "rejected"
    item.reviewed_by_id = current_user.id
    item.reviewed_at = utcnow()
    item.user.account_status = "rejected"
    item.user.is_active_account = False
    notify(item.user, "lecturer_request_rejected", "Lecturer registration update",
           "Your lecturer registration was not approved. Contact your department for clarification.")
    record_audit("lecturer.rejected", "User", target_id=item.user.id, target_label=item.user.full_name,
                 department_id=item.department_id)
    db.session.commit()
    return respond("Lecturer request rejected. The applicant cannot sign in.", "info", fallback=fallback,
                   status_label="Rejected")


# ---------------------------------------------------------------------------
# Lecturer directory
# ---------------------------------------------------------------------------

LECTURER_STATUSES = ("active", "pending", "inactive", "all")


@department_bp.route("/lecturers")
def lecturers():
    department = _department()
    base = User.query.filter_by(department_id=department.id, role="lecturer")
    state = case((User.is_active_account.is_(True), "active"), (User.account_status == "pending", "pending"),
                 else_="inactive")
    counts = dict(base.with_entities(state, func.count()).group_by(state).all())
    filters = {"q": text_arg("q"), "status": choice_arg("status", LECTURER_STATUSES, "all")}
    query = base
    if filters["status"] == "active":
        query = query.filter(User.is_active_account.is_(True))
    elif filters["status"] == "pending":
        query = query.filter(User.is_active_account.is_(False), User.account_status == "pending")
    elif filters["status"] == "inactive":
        query = query.filter(User.is_active_account.is_(False), User.account_status != "pending")
    if filters["q"]:
        like = f"%{filters['q']}%"
        query = query.filter(db.or_(User.full_name.ilike(like), User.email.ilike(like),
                                    User.registration_number.ilike(like)))
    page = paginate(query.order_by(User.is_active_account.desc(), User.full_name.asc()), 30)
    ids = [lecturer.id for lecturer in page.items]
    teaching, pending = defaultdict(list), defaultdict(int)
    if ids:
        rows = (db.session.query(LecturerAssignment.lecturer_id, LecturerAssignment.status, Module.code, Module.name)
                .join(Module, Module.id == LecturerAssignment.module_id)
                .filter(LecturerAssignment.lecturer_id.in_(ids), LecturerAssignment.status.in_(("approved", "pending")),
                        Module.publication_status == "published")
                .order_by(Module.code).all())
        for lecturer_id, status, code, name in rows:
            if status == "approved":
                teaching[lecturer_id].append(code or name)
            else:
                pending[lecturer_id] += 1
    return render_template("department/lecturers.html", department=department, page=page, lecturers=page.items,
                           teaching=teaching, pending=pending, counts=counts, filters=filters,
                           page_args=page_args(filters),
                           pending_requests=LecturerRequest.query.filter_by(
                               department_id=department.id, status="pending").count())


@department_bp.route("/lecturers/<int:user_id>/deactivate", methods=["POST"])
def deactivate_lecturer(user_id):
    lecturer = _department_lecturer(user_id)
    fallback = url_for("department.lecturers")
    if not lecturer.is_active_account:
        return respond("That lecturer is already inactive.", "info", fallback=fallback, ok=False)
    lecturer.is_active_account = False
    lecturer.account_status = "deactivated"
    lecturer.deactivated_at = utcnow()
    lecturer.deactivated_by_id = current_user.id
    notify(lecturer, "account_deactivated", "Lecturer account deactivated",
           "Your lecturer access has been paused by the department. Existing academic content remains preserved.")
    record_audit("lecturer.deactivated", "User", target_id=lecturer.id, target_label=lecturer.full_name,
                 department_id=_department().id)
    db.session.commit()
    return respond(f"{lecturer.full_name} is deactivated. Their records are kept.", fallback=fallback)


@department_bp.route("/lecturers/<int:user_id>/reactivate", methods=["POST"])
def reactivate_lecturer(user_id):
    lecturer = _department_lecturer(user_id)
    fallback = url_for("department.lecturers")
    if lecturer.is_active_account:
        return respond("That lecturer is already active.", "info", fallback=fallback, ok=False)
    lecturer.is_active_account = True
    lecturer.account_status = "active"
    lecturer.deactivated_at = None
    lecturer.deactivated_by_id = None
    notify(lecturer, "account_reactivated", "Lecturer account reactivated",
           "Your lecturer access has been restored. Your approved modules and content are available again.",
           target_url="/lecturer/workspace")
    record_audit("lecturer.reactivated", "User", target_id=lecturer.id, target_label=lecturer.full_name,
                 department_id=_department().id)
    db.session.commit()
    return respond(f"{lecturer.full_name} can use the lecturer workspace again.", fallback=fallback)


# ---------------------------------------------------------------------------
# Curriculum: academic years and modules
# ---------------------------------------------------------------------------

def _clean(value, limit=None):
    text = " ".join((value or "").split())
    return text[:limit] if limit else text


def _module_values(form):
    return {
        "name": _clean(form.get("name")),
        "code": _clean(form.get("code")).upper(),
        "module_type": form.get("module_type") or "",
        "publication_status": form.get("publication_status") or "published",
        "cohort_label": _clean(form.get("cohort_label"), 80),
        "description": (form.get("description") or "").strip()[:5000],
        "academic_year_id": int_arg("academic_year_id", source=form),
        "programme_id": int_arg("programme_id", source=form),
        "nta_level_id": int_arg("nta_level_id", source=form),
        "semester_id": int_arg("semester_id", source=form),
    }


def _module_error(values, *, academic_year_id, programme_id, exclude_id=None):
    if not 3 <= len(values["name"]) <= 200:
        return "Enter a module name of 3–200 characters."
    if not CODE_PATTERN.fullmatch(values["code"]):
        return "Use a module code of 2–30 letters, numbers, spaces, dots, slashes or hyphens."
    if values["module_type"] not in dict(MODULE_TYPES):
        return "Choose a module type."
    if values["publication_status"] not in MODULE_STATUSES:
        return "Choose a valid publication status."
    duplicate = (Module.query.join(Semester).join(NtaLevel)
                 .filter(Module.academic_year_id == academic_year_id, NtaLevel.programme_id == programme_id,
                         func.lower(Module.code) == values["code"].lower()))
    if exclude_id:
        duplicate = duplicate.filter(Module.id != exclude_id)
    duplicate = duplicate.first()
    if duplicate:
        return (f"Module code {values['code']} is already used by “{duplicate.name}” "
                "in this programme and academic year.")
    return None


MODULE_GAPS = ("no_lecturer", "no_resources")
MODULE_VIEW_STATUSES = ("live", "published", "draft", "archived", "all")


def _curriculum_filters():
    filters = {
        "q": text_arg("q"),
        "programme": int_arg("programme"),
        "level": int_arg("level"),
        "semester": int_arg("semester"),
        "type": choice_arg("type", dict(MODULE_TYPES)),
        "status": choice_arg("status", MODULE_VIEW_STATUSES, "live"),
        "year": int_arg("year"),
        "gap": choice_arg("gap", MODULE_GAPS),
    }
    # Links from before the overhaul used ?archived=1.
    if request.args.get("archived") == "1" and "status" not in request.args:
        filters["status"] = "all"
    return filters


def _filtered_modules(filters):
    query = _modules_query()
    if filters["q"]:
        like = f"%{filters['q']}%"
        query = query.filter(db.or_(Module.code.ilike(like), Module.name.ilike(like)))
    if filters["programme"]:
        query = query.filter(Programme.id == filters["programme"])
    if filters["level"]:
        query = query.filter(NtaLevel.level_number == filters["level"])
    if filters["semester"]:
        query = query.filter(Semester.semester_number == filters["semester"])
    if filters["type"]:
        query = query.filter(Module.module_type == filters["type"])
    if filters["year"]:
        query = query.filter(Module.academic_year_id == filters["year"])
    if filters["status"] == "live":
        query = query.filter(Module.publication_status != "archived")
    elif filters["status"] != "all":
        query = query.filter(Module.publication_status == filters["status"])
    if filters["gap"] == "no_lecturer":
        query = query.filter(~_has_lecturer())
    elif filters["gap"] == "no_resources":
        query = query.filter(~_has_resource())
    return query.order_by(Programme.display_order, Programme.name, NtaLevel.level_number,
                          Semester.semester_number, Module.display_order, Module.code, Module.id)


def _module_details(module_ids):
    """Who teaches each module, pending claims and resource counts, for one page of modules."""
    teachers, claims, resources = defaultdict(list), defaultdict(int), {}
    if not module_ids:
        return teachers, claims, resources
    rows = (db.session.query(LecturerAssignment.module_id, LecturerAssignment.status, User.full_name,
                             User.is_active_account)
            .join(User, User.id == LecturerAssignment.lecturer_id)
            .filter(LecturerAssignment.module_id.in_(module_ids),
                    LecturerAssignment.status.in_(("approved", "pending")))
            .order_by(User.full_name).all())
    for module_id, status, name, active in rows:
        if status == "approved":
            teachers[module_id].append({"name": name, "active": active})
        else:
            claims[module_id] += 1
    resources = dict(db.session.query(Resource.module_id, func.count(Resource.id))
                     .filter(Resource.module_id.in_(module_ids)).group_by(Resource.module_id).all())
    return teachers, claims, resources


def _group_modules(modules):
    """Programme → level → semester, in the order the query already returned."""
    groups = []
    for module in modules:
        semester = module.semester
        level = semester.nta_level
        programme = level.programme
        if not groups or groups[-1]["programme"].id != programme.id:
            groups.append({"programme": programme, "levels": []})
        levels = groups[-1]["levels"]
        if not levels or levels[-1]["level"].id != level.id:
            levels.append({"level": level, "semesters": []})
        semesters = levels[-1]["semesters"]
        if not semesters or semesters[-1]["semester"].id != semester.id:
            semesters.append({"semester": semester, "modules": []})
        semesters[-1]["modules"].append(module)
    return groups


def _render_curriculum(form_values=None, *, open_form=None, status=200):
    department = _department()
    programmes = (Programme.query.filter_by(department_id=department.id, is_active=True)
                  .order_by(Programme.display_order, Programme.name).all())
    years = AcademicYear.query.filter_by(department_id=department.id).order_by(AcademicYear.label.desc()).all()
    filters = _curriculum_filters()
    page = paginate(_filtered_modules(filters), MODULES_PER_PAGE)
    teachers, claims, resources = _module_details([module.id for module in page.items])
    levels = sorted({level.level_number for programme in programmes for level in programme.nta_levels})
    current_year = next((year for year in years if year.is_current), None)
    defaults = {"academic_year_id": current_year.id if current_year else None,
                "programme_id": filters["programme"], "module_type": "", "publication_status": "published"}
    live_modules = _live(_modules_query())
    summary = {
        "live": live_modules.count(),
        "no_lecturer": live_modules.filter(~_has_lecturer()).count(),
        "no_resources": live_modules.filter(~_has_resource()).count(),
    }
    return render_template(
        "department/curriculum.html",
        department=department, programmes=programmes, academic_years=years, levels=levels,
        page=page, groups=_group_modules(page.items), teachers=teachers, claims=claims, resources=resources,
        filters=filters, page_args=page_args(filters), module_types=MODULE_TYPES, summary=summary,
        form=form_values or defaults, live=svc.live_version(),
        open_form=open_form or ("module" if request.args.get("add") else None),
        filtered=any(filters[key] for key in ("q", "programme", "level", "semester", "type", "year", "gap"))
        or filters["status"] != "live",
    ), status


@department_bp.route("/curriculum", methods=["GET", "POST"])
def curriculum():
    if request.method == "GET":
        return _render_curriculum()
    action = request.form.get("action")
    if action == "academic_year":
        return _create_year(_department())
    if action == "module":
        return _create_module(_department())
    flash("Unknown curriculum action.", "error")
    return redirect(url_for("department.curriculum"))


def _create_year(department):
    label = _clean(request.form.get("label"), 20)
    match = re.fullmatch(r"(\d{4})/(\d{4})", label)
    if not match or int(match.group(2)) != int(match.group(1)) + 1:
        flash("Use an academic year in the format 2026/2027.", "error")
        return _render_curriculum({"year_label": label}, open_form="year", status=400)
    if AcademicYear.query.filter_by(department_id=department.id, label=label).first():
        flash("That academic year already exists.", "warning")
        return redirect(url_for("department.curriculum"))
    make_current = bool(request.form.get("is_current"))
    if make_current:
        AcademicYear.query.filter_by(department_id=department.id).update({"is_current": False},
                                                                          synchronize_session=False)
    year = AcademicYear(department_id=department.id, label=label, is_current=make_current, status="active",
                        created_by_id=current_user.id)
    db.session.add(year)
    db.session.flush()
    record_audit("academic_year.created", "AcademicYear", target_id=year.id, target_label=year.label,
                 department_id=department.id)
    db.session.commit()
    flash(f"Academic year {label} is ready.", "success")
    return redirect(url_for("department.curriculum"))


def _create_module(department):
    values = _module_values(request.form)
    values["publication_status"] = "published"
    year = (AcademicYear.query.filter_by(id=values["academic_year_id"], department_id=department.id,
                                         status="active").first() if values["academic_year_id"] else None)
    programme = (Programme.query.filter_by(id=values["programme_id"], department_id=department.id).first()
                 if values["programme_id"] else None)
    level = db.session.get(NtaLevel, values["nta_level_id"]) if values["nta_level_id"] else None
    semester = db.session.get(Semester, values["semester_id"]) if values["semester_id"] else None

    if not all((year, programme, level, semester)):
        error = "Choose a valid academic year, programme, level and semester."
    elif level.programme_id != programme.id or semester.nta_level_id != level.id:
        error = "The selected level and semester do not belong to that programme."
    else:
        error = _module_error(values, academic_year_id=year.id, programme_id=programme.id)
    if error:
        flash(error, "error")
        return _render_curriculum(values, open_form="module", status=400)

    next_order = (db.session.query(func.max(Module.display_order)).filter_by(semester_id=semester.id).scalar()
                  or 0) + 1
    module = Module(semester_id=semester.id, academic_year_id=year.id, name=values["name"], code=values["code"],
                    module_type=values["module_type"], cohort_label=values["cohort_label"] or None,
                    description=values["description"] or None, publication_status="published", is_active=True,
                    display_order=next_order, created_by_id=current_user.id, provenance="hod_manual")
    db.session.add(module)
    db.session.flush()
    record_audit("module.created", "Module", target_id=module.id, target_label=f"{module.code} · {module.name}",
                 department_id=department.id,
                 details={"academic_year": year.label, "programme": programme.name,
                          "nta_level": level.level_number, "semester": semester.semester_number,
                          "module_type": module.module_type})
    db.session.commit()
    flash(f"{module.code} · {module.name} is published to {year.label}.", "success")
    return redirect(url_for("department.curriculum", programme=programme.id, level=level.level_number,
                            semester=semester.semester_number))


@department_bp.route("/curriculum/years/<int:year_id>/current", methods=["POST"])
def set_current_year(year_id):
    department = _department()
    year = AcademicYear.query.filter_by(id=year_id, department_id=department.id).first_or_404()
    AcademicYear.query.filter_by(department_id=department.id).update({"is_current": False},
                                                                      synchronize_session=False)
    year.is_current = True
    year.status = "active"
    record_audit("academic_year.set_current", "AcademicYear", target_id=year.id, target_label=year.label,
                 department_id=department.id)
    db.session.commit()
    flash(f"{year.label} is now the current academic year.", "success")
    return redirect(url_for("department.curriculum"))


@department_bp.route("/curriculum/modules/<int:module_id>/archive", methods=["POST"])
def archive_module(module_id):
    module = _department_module(module_id)
    fallback = url_for("department.curriculum")
    if module.publication_status == "archived":
        return respond("That module is already archived.", "info", fallback=fallback, ok=False)
    module.publication_status = "archived"
    module.is_active = False
    record_audit("module.archived", "Module", target_id=module.id,
                 target_label=f"{module.code or 'Code pending'} · {module.name}", department_id=_department().id)
    db.session.commit()
    webhooks.module_archived(module)
    return respond(f"{module.code or module.name} archived. Its history and resources are kept.",
                   fallback=fallback, status_label="Archived")


@department_bp.route("/curriculum/modules/<int:module_id>/edit", methods=["GET", "POST"])
def edit_module(module_id):
    module = _department_module(module_id)
    values = {
        "name": module.name, "code": module.code or "", "module_type": module.module_type,
        "publication_status": module.publication_status, "cohort_label": module.cohort_label or "",
        "description": module.description or "",
    }
    status = 200
    if request.method == "POST":
        values = _module_values(request.form)
        error = _module_error(values, academic_year_id=module.academic_year_id,
                              programme_id=module.semester.nta_level.programme_id, exclude_id=module.id)
        if error:
            flash(error, "error")
            status = 400
        else:
            before = {key: getattr(module, key) for key in ("name", "code", "module_type", "publication_status")}
            module.name = values["name"]
            module.code = values["code"]
            module.module_type = values["module_type"]
            module.cohort_label = values["cohort_label"] or None
            module.description = values["description"] or None
            module.publication_status = values["publication_status"]
            module.is_active = values["publication_status"] == "published"
            after = {key: getattr(module, key) for key in before}
            record_audit("module.updated", "Module", target_id=module.id,
                         target_label=f"{module.code} · {module.name}", department_id=_department().id,
                         details={"before": before, "after": after})
            db.session.commit()
            flash(f"{module.code} saved.", "success")
            return redirect(url_for("department.curriculum", programme=module.semester.nta_level.programme_id,
                                    level=module.semester.nta_level.level_number,
                                    semester=module.semester.semester_number))
    teachers, claims, resources = _module_details([module.id])
    history = (AuditLog.query.filter_by(target_type="Module", target_id=str(module.id))
               .order_by(AuditLog.created_at.desc(), AuditLog.id.desc()).limit(10).all())
    return render_template("department/edit_module.html", department=_department(), module=module, form=values,
                           module_types=MODULE_TYPES, teachers=teachers[module.id], claims=claims[module.id],
                           resource_count=resources.get(module.id, 0), history=history), status


# ---------------------------------------------------------------------------
# Students: placement until SOMA is connected
# ---------------------------------------------------------------------------

def _department_programmes():
    return (Programme.query.filter_by(department_id=_department().id, is_active=True)
            .order_by(Programme.display_order, Programme.name).all())


@department_bp.route("/students")
def students():
    department = _department()
    programmes = _department_programmes()
    base = User.query.filter_by(role="student", department_id=department.id)
    query, filters = filter_students(base, programme_ids={programme.id for programme in programmes})
    page = paginate(query.order_by(User.full_name, User.id), 50)
    return render_template("department/students.html", area="department", department=department, page=page,
                           students=page.items, filters=filters, page_args=page_args(filters),
                           programmes=programmes, departments=[], total=base.count(),
                           unplaced=base.filter(unplaced_filter()).count())


@department_bp.route("/students/<int:user_id>", methods=["GET", "POST"])
def student_context(user_id):
    student = _department_student(user_id)
    department = _department()
    if request.method == "POST":
        programme_id = int_arg("programme_id", source=request.form)
        programme = db.session.get(Programme, programme_id) if programme_id else None
        try:
            if programme is not None and programme.department_id != department.id:
                raise academic_context.AcademicContextError("Choose a programme in your department.")
            academic_context.set_internal_context(
                student, programme_id=programme_id,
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
        return redirect(url_for("department.student_context", user_id=user_id))
    return _render_student_context(
        "department", student,
        programmes=_department_programmes(),
        academic_years=AcademicYear.query.filter_by(department_id=department.id)
        .order_by(AcademicYear.label.desc()).all(),
    )


def _render_student_context(area, student, *, programmes, academic_years):
    """Shared by the HOD and admin placement pages."""
    registered_ids = {row.module_id for row in StudentModuleRegistration.query.filter_by(student_id=student.id)}
    modules = []
    if student.programme_id:
        modules = (Module.query.join(Semester).join(NtaLevel)
                   .filter(NtaLevel.programme_id == student.programme_id, Module.publication_status == "published")
                   .order_by(NtaLevel.level_number, Semester.semester_number, Module.display_order, Module.code)
                   .all())
    return render_template(
        "department/student_context.html", area=area, department=student.department, student=student,
        programmes=programmes, academic_years=academic_years, modules=modules, registered_ids=registered_ids,
        context=academic_context.describe_context(student),
        sync_logs=IntegrationSyncLog.query.filter_by(student_id=student.id)
        .order_by(IntegrationSyncLog.created_at.desc()).limit(10).all(),
    )


@department_bp.route("/students/<int:user_id>/soma-sync", methods=["POST"])
def student_soma_sync(user_id):
    student = _department_student(user_id)
    result = academic_context.sync_from_soma(student, triggered_by=current_user)
    db.session.commit()
    flash(result["message"], "success" if result["ok"] else "warning")
    return redirect(url_for("department.student_context", user_id=user_id))


# ---------------------------------------------------------------------------
# Module claims
# ---------------------------------------------------------------------------

CLAIM_STATUSES = ("pending", "approved", "rejected", "all")


@department_bp.route("/module-claims")
def module_claims():
    base = (LecturerAssignment.query.join(Module).join(Semester).join(NtaLevel).join(Programme)
            .filter(Programme.department_id == _department().id))
    counts = dict(base.with_entities(LecturerAssignment.status, func.count())
                  .group_by(LecturerAssignment.status).all())
    filters = {"status": choice_arg("status", CLAIM_STATUSES, "pending" if counts.get("pending") else "all"),
               "q": text_arg("q")}
    query = base if filters["status"] == "all" else base.filter(LecturerAssignment.status == filters["status"])
    if filters["q"]:
        like = f"%{filters['q']}%"
        query = query.join(User, User.id == LecturerAssignment.lecturer_id).filter(db.or_(
            Module.code.ilike(like), Module.name.ilike(like), User.full_name.ilike(like)))
    page = paginate(query.order_by(case((LecturerAssignment.status == "pending", 0), else_=1),
                                   LecturerAssignment.created_at.desc()), 30)
    return render_template("department/module_claims.html", department=_department(), page=page,
                           claims=page.items, counts=counts, filters=filters, page_args=page_args(filters))


@department_bp.route("/module-claims/<int:claim_id>/approve", methods=["POST"])
def approve_claim(claim_id):
    claim = _department_claim(claim_id)
    fallback = url_for("department.module_claims")
    if not claim.lecturer.is_active_account:
        return respond("Reactivate this lecturer before approving module access.", "error",
                       fallback=fallback, ok=False)
    if claim.status == "approved":
        return respond("This claim is already approved.", "info", fallback=fallback, ok=False)
    claim.status = "approved"
    claim.reviewed_by_id = current_user.id
    claim.reviewed_at = utcnow()
    claim.rejection_reason = None
    notify(claim.lecturer, "module_claim_approved",
           f"Module claim approved: {claim.module.code or claim.module.name}",
           f"You can now manage {claim.module.name}, its topics, resources and private student questions.",
           target_url="/lecturer/workspace")
    record_audit("module_claim.approved", "LecturerAssignment", target_id=claim.id,
                 target_label=f"{claim.lecturer.full_name} · {claim.module.name}", department_id=_department().id)
    db.session.commit()
    return respond(f"{claim.lecturer.full_name} now teaches {claim.module.code or claim.module.name}.",
                   fallback=fallback, status_label="Approved")


@department_bp.route("/module-claims/<int:claim_id>/reject", methods=["POST"])
def reject_claim(claim_id):
    claim = _department_claim(claim_id)
    fallback = url_for("department.module_claims")
    if claim.status == "rejected":
        return respond("This claim is already rejected.", "info", fallback=fallback, ok=False)
    claim.status = "rejected"
    claim.reviewed_by_id = current_user.id
    claim.reviewed_at = utcnow()
    claim.rejection_reason = (request.form.get("reason") or "").strip()[:500] or None
    notify(claim.lecturer, "module_claim_rejected",
           f"Module claim update: {claim.module.code or claim.module.name}",
           claim.rejection_reason or "Your module claim was not approved. Contact the HOD if clarification is needed.",
           target_url="/lecturer/workspace")
    record_audit("module_claim.rejected", "LecturerAssignment", target_id=claim.id,
                 target_label=f"{claim.lecturer.full_name} · {claim.module.name}", department_id=_department().id)
    db.session.commit()
    return respond("Module claim rejected.", "info", fallback=fallback, status_label="Rejected")


# ---------------------------------------------------------------------------
# Audit log
# ---------------------------------------------------------------------------

@department_bp.route("/audit-log")
def audit_log():
    base = AuditLog.query.filter_by(department_id=_department().id)
    query, filters = filter_audit(base)
    page = paginate(query, 50)
    return render_template("department/audit_log.html", area="department", department=_department(), page=page,
                           audit_logs=page.items, filters=filters, page_args=page_args(filters),
                           actions=audit_actions(base), departments=[])
