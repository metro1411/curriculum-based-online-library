"""
routes/api.py
-------------
Versioned JSON API at /api/v1 (see docs/API.md and /api/v1/openapi.json).

Two ways in:

* **API key** - ``Authorization: Bearer bib_...`` for other systems. Stateless,
  CSRF-exempt, scope-checked and rate-limited per key. Keys see published,
  institution-wide data only and cannot use the personal (``/me``) or AI
  endpoints.
* **Browser session** - the signed-in user (Flask-Login), scoped to their own
  learning or teaching space exactly as the web app is. Unsafe methods still
  need the CSRF token.

Every error is JSON: ``{"ok": false, "error": "<message>", "code": "<code>"}``.
"""

from __future__ import annotations

from datetime import datetime, timezone
from functools import wraps

from flask import Blueprint, abort, current_app, g, jsonify, request, url_for
from flask_login import current_user
from sqlalchemy import func
from sqlalchemy.orm import joinedload, selectinload
from werkzeug.exceptions import HTTPException

from biblion import database
from biblion.ai import engine as ai_engine
from biblion.extensions import csrf, db
from biblion.integrations import api_keys, openapi
from biblion.learning.activity import is_academic_question
from biblion.learning.insights import record_learning_event
from biblion.models import (
    CurriculumVersion, Department, LecturerAssignment, Module, ModulePrerequisite, NtaLevel, Programme,
    Resource, Semester, StudentModuleRegistration, User,
)

api_bp = Blueprint("api", __name__, url_prefix="/api/v1")
# Key requests carry no cookie, so CSRF does not apply to them; session
# requests are checked by hand in ``_authenticate`` below.
csrf.exempt(api_bp)

DEFAULT_PER_PAGE = 100
MAX_PER_PAGE = 500

_ERROR_CODES = {
    400: "bad_request", 401: "unauthorized", 403: "forbidden", 404: "not_found",
    405: "method_not_allowed", 413: "too_large", 429: "rate_limited",
}


# ---------------------------------------------------------------------------
# Authentication, errors and shared helpers
# ---------------------------------------------------------------------------

def _error(status, code, message, headers=None):
    response = jsonify(ok=False, error=message, code=code)
    response.status_code = status
    for name, value in (headers or {}).items():
        response.headers[name] = value
    return response


class ApiError(HTTPException):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.code, self.api_code, self.description = status, code, message


@api_bp.errorhandler(HTTPException)
def _http_error(exc):
    code = getattr(exc, "api_code", None) or _ERROR_CODES.get(exc.code, "error")
    message = exc.description if isinstance(exc, ApiError) or exc.code == 400 else {
        401: "Sign in or send an API key.",
        403: "You do not have access to this.",
        404: "Not found.",
        405: "This method is not allowed here.",
    }.get(exc.code, exc.description or "Request failed.")
    return _error(exc.code or 500, code, message)


def _is_key():
    return g.get("api_key") is not None


@api_bp.before_request
def _authenticate():
    g.api_key = None
    header = request.headers.get("Authorization", "")
    if header[:7].lower() == "bearer ":
        key = api_keys.authenticate(header[7:].strip())
        if key is None:
            return _error(401, "invalid_api_key", "The API key is unknown, revoked or expired.",
                          {"WWW-Authenticate": 'Bearer realm="biblion"'})
        limit = int(current_app.config.get("API_RATE_LIMIT_PER_MINUTE", 120))
        allowed, remaining, reset = api_keys.rate_limiter.hit(key.id, limit)
        g.rate_limit = (limit, remaining, reset)
        if not allowed:
            return _error(429, "rate_limited", f"Rate limit of {limit} requests a minute reached.",
                          {"Retry-After": str(reset)})
        g.api_key = key
        return None
    if request.method not in ("GET", "HEAD", "OPTIONS") and current_app.config.get("WTF_CSRF_ENABLED", True):
        csrf.protect()
    return None


@api_bp.after_request
def _api_headers(response):
    if g.get("rate_limit"):
        limit, remaining, reset = g.rate_limit
        response.headers["X-RateLimit-Limit"] = str(limit)
        response.headers["X-RateLimit-Remaining"] = str(remaining)
        response.headers["X-RateLimit-Reset"] = str(reset)
    response.headers.setdefault("Cache-Control", "no-store")
    return response


def api_access(scope=None, *, session="any"):
    """Who may call a view.

    ``scope``: the scope an API key needs (``None`` = any valid key).
    ``session``: ``"any"`` signed-in user, ``"admin"`` only, or ``None`` = keys only.
    """
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if _is_key():
                if scope and not api_keys.has_scope(g.api_key, scope):
                    return _error(403, "insufficient_scope", f"This API key needs the '{scope}' scope.")
                return view(*args, **kwargs)
            if not current_user.is_authenticated:
                return _error(401, "unauthorized", "Sign in or send an API key.",
                              {"WWW-Authenticate": 'Bearer realm="biblion"'})
            if session is None or (session == "admin" and not current_user.is_admin):
                return _error(403, "forbidden", "You do not have access to this.")
            return view(*args, **kwargs)
        return wrapper
    return decorator


def session_only(view):
    """Personal endpoints: a signed-in user, never an API key."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if _is_key():
            return _error(403, "session_required", "This endpoint is for signed-in users, not API keys.")
        if not current_user.is_authenticated:
            return _error(401, "unauthorized", "Sign in to use this endpoint.")
        return view(*args, **kwargs)
    return wrapper


def _int_arg(name, default=None, *, minimum=None, maximum=None):
    raw = request.args.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError:
        raise ApiError(400, "invalid_parameter", f"'{name}' must be a whole number.") from None
    if (minimum is not None and value < minimum) or (maximum is not None and value > maximum):
        raise ApiError(400, "invalid_parameter",
                       f"'{name}' must be between {minimum} and {maximum}." if maximum is not None
                       else f"'{name}' must be at least {minimum}.")
    return value


def _bool_arg(name):
    return (request.args.get(name) or "").lower() in ("1", "true", "yes")


def _updated_since():
    raw = (request.args.get("updated_since") or "").strip()
    if not raw:
        return None
    try:
        value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        raise ApiError(400, "invalid_parameter",
                       "'updated_since' must be an ISO 8601 date-time, e.g. 2026-01-31T00:00:00Z.") from None
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _paginate(query):
    page = _int_arg("page", 1, minimum=1)
    per_page = _int_arg("per_page", DEFAULT_PER_PAGE, minimum=1, maximum=MAX_PER_PAGE)
    total = query.order_by(None).count()
    items = query.limit(per_page).offset((page - 1) * per_page).all()
    pages = (total + per_page - 1) // per_page
    return items, {"page": page, "per_page": per_page, "total": total, "pages": pages,
                   "next_page": page + 1 if page < pages else None}


def _iso(value):
    return value.isoformat() if value else None


# ---------------------------------------------------------------------------
# Visibility
# ---------------------------------------------------------------------------

def _registered_module_ids():
    return [row.module_id for row in StudentModuleRegistration.query.filter_by(
        student_id=current_user.id, status="registered")]


def _published_modules():
    return Module.query.filter(Module.is_active.is_(True), Module.publication_status == "published")


def _visible_module_query():
    """Keys: published modules. Sessions: the user's learning or teaching space."""
    if _is_key():
        if _bool_arg("include_archived"):
            return Module.query.filter(db.or_(
                db.and_(Module.is_active.is_(True), Module.publication_status == "published"),
                Module.publication_status == "archived",
            ))
        return _published_modules()
    if current_user.is_student:
        if not current_user.programme_id:
            return Module.query.filter(Module.id == -1)
        query = Module.query.join(Semester).join(NtaLevel).filter(
            NtaLevel.programme_id == current_user.programme_id,
            Module.is_active.is_(True),
            Module.publication_status == "published",
        )
        if current_user.semester_id:
            query = query.filter(Module.semester_id == current_user.semester_id)
        if current_user.academic_year_id:
            query = query.filter(Module.academic_year_id == current_user.academic_year_id)
        registered = _registered_module_ids()
        if registered:
            query = Module.query.filter(db.or_(
                Module.id.in_([m.id for m in query.all()]),
                db.and_(Module.id.in_(registered), Module.publication_status == "published",
                        Module.is_active.is_(True)),
            ))
        return query
    if current_user.is_lecturer:
        return Module.query.join(LecturerAssignment).filter(
            LecturerAssignment.lecturer_id == current_user.id,
            LecturerAssignment.status == "approved",
        )
    if current_user.is_department_head:
        return Module.query.join(Semester).join(NtaLevel).join(Programme).filter(
            Programme.department_id == current_user.department_id
        )
    if current_user.is_admin:
        return Module.query
    abort(403)


def _visible_resource_query():
    """Keys: verified resources in published modules. Sessions: as the web app."""
    if _is_key():
        return Resource.query.join(Module, Resource.module_id == Module.id).filter(
            Resource.verification_status == "verified",
            Module.is_active.is_(True),
            Module.publication_status == "published",
        )
    if current_user.is_student:
        if not current_user.programme_id:
            return Resource.query.filter(Resource.id == -1)
        query = Resource.query.join(Module).join(Semester).join(NtaLevel).filter(
            NtaLevel.programme_id == current_user.programme_id,
            Resource.verification_status == "verified",
            Module.is_active.is_(True),
            Module.publication_status == "published",
        )
        if current_user.semester_id:
            query = query.filter(Module.semester_id == current_user.semester_id)
        if current_user.academic_year_id:
            query = query.filter(Module.academic_year_id == current_user.academic_year_id)
        registered = _registered_module_ids()
        if registered:
            query = Resource.query.join(Module).filter(
                Resource.verification_status == "verified",
                db.or_(Resource.id.in_([r.id for r in query.all()]),
                       db.and_(Module.id.in_(registered), Module.publication_status == "published",
                               Module.is_active.is_(True))),
            )
        return query
    if current_user.is_lecturer:
        return Resource.query.join(
            LecturerAssignment, LecturerAssignment.module_id == Resource.module_id
        ).filter(
            LecturerAssignment.lecturer_id == current_user.id,
            LecturerAssignment.status == "approved",
        )
    if current_user.is_department_head:
        return Resource.query.join(Module).join(Semester).join(NtaLevel).join(Programme).filter(
            Programme.department_id == current_user.department_id
        )
    if current_user.is_admin:
        return Resource.query
    abort(403)


def _sees_unverified():
    return not _is_key() and not current_user.is_student


# ---------------------------------------------------------------------------
# Serializers
# ---------------------------------------------------------------------------

def _module_json(m, resource_counts):
    semester = m.semester
    level = semester.nta_level
    programme = level.programme
    return {
        "id": m.id, "name": m.name, "code": m.code, "description": m.description,
        "module_type": m.module_type, "type_label": m.type_label, "credits": m.credits_label,
        "department_id": programme.department_id, "department": programme.department.name,
        "programme_id": programme.id, "programme": programme.name,
        "nta_level": level.level_number, "year_label": level.year_label,
        "semester_id": m.semester_id, "semester": semester.semester_number,
        "prerequisites": [{"id": p.id, "code": p.code, "name": p.name} for p in m.prerequisites],
        "curriculum_version": m.curriculum_version.label if m.curriculum_version else None,
        "provenance": m.provenance,
        "academic_year": m.academic_year.label if m.academic_year else None,
        "publication_status": m.publication_status,
        "is_archived": m.publication_status == "archived",
        "updated_at": _iso(m.updated_at),
        "resource_count": resource_counts.get(m.id, 0),
    }


def _resource_counts(module_ids):
    if not module_ids:
        return {}
    query = db.session.query(Resource.module_id, func.count(Resource.id)).filter(
        Resource.module_id.in_(module_ids))
    if not _sees_unverified():
        query = query.filter(Resource.verification_status == "verified")
    return dict(query.group_by(Resource.module_id).all())


def _resource_summary(r):
    module = r.module
    level = module.semester.nta_level
    return {
        "id": r.id,
        "title": r.title,
        "description": r.description,
        "learning_objectives": r.learning_objectives,
        "lecturer_remarks": r.lecturer_remarks,
        "topic": r.topic.title if r.topic else None,
        "curriculum": {
            "department": level.programme.department.name,
            "programme": level.programme.name,
            "nta_level": level.level_number,
            "year_label": level.year_label,
            "semester": module.semester.semester_number,
            "module": module.name,
            "module_code": module.code,
            "academic_year": module.academic_year.label if module.academic_year else None,
        },
        "resource_type": r.resource_type,
        "type_label": r.type_label,
        "module_id": r.module_id,
        "verification_status": r.verification_status,
        "is_external": r.is_external,
        "external_url": r.external_url,
        "has_file": bool(r.stored_filename),
        "mime_type": r.mime_type,
        "file_size_bytes": r.file_size_bytes,
        "created_at": _iso(r.created_at),
        "updated_at": _iso(r.updated_at),
        "view_url": url_for("student.resource_view", resource_id=r.id, _external=_is_key()),
    }


def _user_json(user, *, identity):
    data = {
        "id": user.id, "role": user.role, "full_name": user.full_name,
        "department": {"id": user.department.id, "name": user.department.name} if user.department else None,
    }
    if user.is_student:
        data["placement"] = {
            "programme": {"id": user.programme.id, "name": user.programme.name} if user.programme else None,
            "nta_level": user.nta_level.level_number if user.nta_level else None,
            "semester": user.semester.semester_number if user.semester else None,
            "academic_year": user.academic_year.label if user.academic_year else None,
        }
    if identity:
        data["email"] = user.email
        data["registration_number"] = user.registration_number
    return data


def _version_json(v):
    return {
        "id": v.id, "label": v.label, "academic_year": v.academic_year_label,
        "status": v.status, "is_demo": v.is_demo,
        "published_at": _iso(v.published_at), "updated_at": _iso(v.updated_at),
        "modules": Module.query.filter_by(curriculum_version_id=v.id).count(),
    }


# ---------------------------------------------------------------------------
# Public
# ---------------------------------------------------------------------------

@api_bp.route("/health")
def health():
    """No authentication. 200 when the database answers, otherwise 503."""
    try:
        database.ping()
        state = "ok"
    except Exception:  # noqa: BLE001
        db.session.rollback()
        state = "unreachable"
    return jsonify(ok=state == "ok", status="ok" if state == "ok" else "degraded",
                   database=state, api_version="v1"), (200 if state == "ok" else 503)


@api_bp.route("/openapi.json")
def openapi_spec():
    return jsonify(openapi.build_spec(request.url_root.rstrip("/") + "/api/v1"))


# ---------------------------------------------------------------------------
# Institution and curriculum structure
# ---------------------------------------------------------------------------

@api_bp.route("/institution")
@api_access()
def institution():
    live = (CurriculumVersion.query.filter_by(status="published")
            .order_by(CurriculumVersion.published_at.desc(), CurriculumVersion.id.desc()).first())
    return jsonify(
        institution=dict(current_app.config["INSTITUTION"]),
        app_name=current_app.config["APP_NAME"],
        api_version="v1",
        live_curriculum=_version_json(live) if live else None,
    )


@api_bp.route("/departments")
@api_access("curriculum:read")
def departments():
    rows = Department.query.order_by(Department.display_order, Department.id).all()
    return jsonify(departments=[{
        "id": d.id, "name": d.name, "slug": d.slug, "description": d.description,
        "is_active": d.is_active, "programme_count": len(d.programmes),
    } for d in rows])


@api_bp.route("/curriculum")
@api_access("curriculum:read")
def curriculum():
    """Full nested curriculum tree, active flags included."""
    payload = []
    departments_query = Department.query.order_by(Department.display_order)
    if not _is_key():
        if current_user.is_student and current_user.department_id:
            departments_query = departments_query.filter(Department.id == current_user.department_id)
        elif current_user.is_department_head and current_user.department_id:
            departments_query = departments_query.filter(Department.id == current_user.department_id)
    for dept in departments_query.all():
        dept_json = {
            "id": dept.id, "name": dept.name, "slug": dept.slug, "is_active": dept.is_active,
            "programmes": [],
        }
        for prog in dept.programmes:
            prog_json = {
                "id": prog.id, "name": prog.name, "slug": prog.slug, "is_active": prog.is_active,
                "nta_levels": [],
            }
            for level in prog.nta_levels:
                level_json = {
                    "id": level.id, "level_number": level.level_number, "year_label": level.year_label,
                    "is_active": level.is_active, "semesters": [],
                }
                for sem in level.semesters:
                    modules = [m for m in sem.modules if m.is_published] if _is_key() else sem.modules
                    level_json["semesters"].append({
                        "id": sem.id, "semester_number": sem.semester_number,
                        "is_active": sem.is_active,
                        "modules": [{"id": m.id, "name": m.name, "code": m.code,
                                     "module_type": m.module_type,
                                     "academic_year": m.academic_year.label if m.academic_year else None,
                                     "publication_status": m.publication_status}
                                    for m in modules],
                    })
                prog_json["nta_levels"].append(level_json)
            dept_json["programmes"].append(prog_json)
        payload.append(dept_json)
    return jsonify(departments=payload)


@api_bp.route("/programmes")
@api_access("curriculum:read")
def programmes():
    department_id = _int_arg("department_id")
    query = Programme.query
    if not _is_key():
        if current_user.is_student and current_user.programme_id:
            query = query.filter(Programme.id == current_user.programme_id)
        elif current_user.is_department_head and current_user.department_id:
            query = query.filter(Programme.department_id == current_user.department_id)
    if department_id:
        query = query.filter_by(department_id=department_id)
    return jsonify(programmes=[
        {"id": p.id, "name": p.name, "slug": p.slug, "department_id": p.department_id,
         "department": p.department.name, "description": p.description, "is_active": p.is_active}
        for p in query.order_by(Programme.display_order, Programme.id).all()
    ])


@api_bp.route("/levels")
@api_access("curriculum:read")
def levels():
    """NTA levels and their semesters, optionally for one programme."""
    query = NtaLevel.query.options(selectinload(NtaLevel.semesters))
    programme_id = _int_arg("programme_id")
    if programme_id:
        query = query.filter(NtaLevel.programme_id == programme_id)
    return jsonify(levels=[{
        "id": level.id, "programme_id": level.programme_id, "level_number": level.level_number,
        "label": level.label, "year_label": level.year_label, "is_active": level.is_active,
        "semesters": [{"id": s.id, "semester_number": s.semester_number, "is_active": s.is_active}
                      for s in level.semesters],
    } for level in query.order_by(NtaLevel.programme_id, NtaLevel.level_number).all()])


@api_bp.route("/modules")
@api_access("curriculum:read")
def modules():
    query = _visible_module_query()
    semester_id = _int_arg("semester_id")
    if semester_id and (_is_key() or not current_user.is_student):
        query = query.filter(Module.semester_id == semester_id)
    structure = db.select(Semester.id).join(NtaLevel, Semester.nta_level_id == NtaLevel.id)
    narrowed = False
    for name, column in (("programme_id", NtaLevel.programme_id), ("level", NtaLevel.level_number),
                         ("semester", Semester.semester_number)):
        value = _int_arg(name)
        if value is not None:
            structure, narrowed = structure.where(column == value), True
    department_id = _int_arg("department_id")
    if department_id:
        structure = structure.join(Programme, NtaLevel.programme_id == Programme.id).where(
            Programme.department_id == department_id)
        narrowed = True
    if narrowed:
        query = query.filter(Module.semester_id.in_(structure))
    code = (request.args.get("code") or "").strip()
    if code:
        query = query.filter(func.upper(Module.code) == code.upper()[:50])
    since = _updated_since()
    if since:
        query = query.filter(Module.updated_at >= since)
    query = query.options(selectinload(Module.prerequisite_links).joinedload(ModulePrerequisite.prerequisite))
    items, pagination = _paginate(query.order_by(Module.display_order, Module.id))
    counts = _resource_counts([m.id for m in items])
    return jsonify(modules=[_module_json(m, counts) for m in items], pagination=pagination)


@api_bp.route("/modules/<int:module_id>")
@api_access("curriculum:read")
def module_detail(module_id):
    module = _visible_module_query().filter(Module.id == module_id).first_or_404()
    data = _module_json(module, _resource_counts([module.id]))
    data["required_by"] = [
        {"id": link.module.id, "code": link.module.code, "name": link.module.name}
        for link in ModulePrerequisite.query.filter_by(prerequisite_module_id=module.id)
        .options(joinedload(ModulePrerequisite.module)).all()
        if link.module and (link.module.is_published or not _is_key())
    ]
    return jsonify(module=data)


@api_bp.route("/curriculum/versions")
@api_access("curriculum:read")
def curriculum_versions():
    """Administrators and HODs see every upload; keys and others see the live and replaced ones only."""
    query = CurriculumVersion.query.order_by(CurriculumVersion.created_at.desc())
    if _is_key() or not (current_user.is_admin or current_user.is_department_head):
        query = query.filter(CurriculumVersion.status.in_(("published", "archived")))
    return jsonify(versions=[_version_json(v) for v in query.all()])


@api_bp.route("/curriculum/versions/<int:version_id>")
@api_access("curriculum:read")
def curriculum_version_detail(version_id):
    version = db.get_or_404(CurriculumVersion, version_id)
    staff = not _is_key() and (current_user.is_admin or current_user.is_department_head)
    if not staff and version.status not in ("published", "archived"):
        abort(404)
    payload = _version_json(version)
    if staff:
        payload["entries"] = [{
            "id": e.id, "programme": e.programme.name if e.programme else None,
            "department": e.programme.department_name if e.programme else None,
            "nta_level": e.nta_level, "semester": e.semester_number, "module_code": e.module_code,
            "module_name": e.module_name, "credits": str(e.credits) if e.credits is not None else None,
            "prerequisites": e.prerequisite_list, "origin": e.origin,
        } for e in version.entries]
    return jsonify(version=payload)


# ---------------------------------------------------------------------------
# Resources
# ---------------------------------------------------------------------------

@api_bp.route("/resources")
@api_access("resources:read")
def resources():
    query = _visible_resource_query()
    module_id = _int_arg("module_id")
    if module_id:
        query = query.filter(Resource.module_id == module_id)
    resource_type = (request.args.get("resource_type") or "").strip()
    if resource_type:
        query = query.filter(Resource.resource_type == resource_type[:30])
    since = _updated_since()
    if since:
        query = query.filter(Resource.updated_at >= since)
    items, pagination = _paginate(query.order_by(Resource.created_at.desc(), Resource.id.desc()))
    return jsonify(resources=[_resource_summary(r) for r in items], pagination=pagination)


@api_bp.route("/resources/<int:resource_id>")
@api_access("resources:read")
def resource_detail(resource_id):
    r = _visible_resource_query().filter(Resource.id == resource_id).first_or_404()
    return jsonify(resource=_resource_summary(r))


# ---------------------------------------------------------------------------
# User directory (keys with users:read, or the Curriculum Administrator)
# ---------------------------------------------------------------------------

def _directory_query():
    return User.query.filter(User.is_active_account.is_(True), User.account_status == "active")


def _identity_allowed():
    return api_keys.has_scope(g.api_key, "users:identity") if _is_key() else current_user.is_admin


@api_bp.route("/users")
@api_access("users:read", session="admin")
def users():
    query = _directory_query()
    role = (request.args.get("role") or "").strip()
    if role:
        if role not in ("student", "lecturer", "department_head", "admin"):
            raise ApiError(400, "invalid_parameter", "'role' must be student, lecturer, department_head or admin.")
        query = query.filter(User.role == role)
    for name, column in (("department_id", User.department_id), ("programme_id", User.programme_id)):
        value = _int_arg(name)
        if value:
            query = query.filter(column == value)
    items, pagination = _paginate(query.order_by(User.id))
    identity = _identity_allowed()
    return jsonify(users=[_user_json(u, identity=identity) for u in items], pagination=pagination)


@api_bp.route("/users/<int:user_id>")
@api_access("users:read", session="admin")
def user_detail(user_id):
    user = _directory_query().filter(User.id == user_id).first_or_404()
    return jsonify(user=_user_json(user, identity=_identity_allowed()))


# ---------------------------------------------------------------------------
# Personal endpoints for the signed-in user (never API keys)
# ---------------------------------------------------------------------------

@api_bp.route("/ai/ask", methods=["POST"])
@session_only
def ai_ask():
    """JSON mirror of the interactive AI assistant for signed-in students."""
    if not current_user.is_student:
        return _error(403, "forbidden", "Only student accounts may use the AI assistant.")
    if not ai_engine.is_available():
        return _error(503, "ai_unavailable", ai_engine.UNAVAILABLE_MESSAGE)

    data = request.get_json(silent=True) or {}
    question = (data.get("question") or "").strip() if isinstance(data.get("question"), str) else ""
    mode = data.get("mode") or ai_engine.DEFAULT_MODE
    module_id = data.get("module_id")

    if not question:
        return _error(400, "bad_request", "A 'question' field is required.")
    if len(question) > 4000:
        return _error(400, "bad_request", "That question is too long. Please shorten it.")
    if module_id not in (None, ""):
        try:
            module_id = int(module_id)
        except (TypeError, ValueError):
            return _error(400, "bad_request", "'module_id' must be a number.")
    else:
        module_id = None

    module = (
        _visible_module_query().filter(Module.id == module_id).first()
        if module_id else None
    )
    if module_id and module is None:
        return _error(404, "not_found", "The requested module was not found.")
    result = ai_engine.ask(mode=mode, question=question, module=module, student=current_user)

    if not result["ok"]:
        return _error(503, "ai_unavailable", result["error"])

    event_module = module or _visible_module_query().order_by(Module.display_order).first()
    if event_module and is_academic_question(
        question, has_module_context=bool(module)
    ):
        record_learning_event(
            current_user.id,
            event_module.id,
            "academic_ai_question",
            duration_minutes=0,
            detail=(
                f"Private academic question · {module.name}"
                if module else "Private general academic question"
            ),
            qualifies_for_streak=True,
        )
        db.session.commit()

    return jsonify(
        ok=True,
        answer_text=result["answer_text"],
        general_guidance=result["general_guidance"],
        context_label=result.get("context_label"),
        context_label_text=result.get("context_label_text"),
        curriculum_context=result.get("curriculum_context"),
        curriculum_sources=result.get("curriculum_sources", []),
        prospectus_sources=result.get("prospectus_sources", []),
        sources=[{"id": r.id, "title": r.title, "type": r.type_label} for r in result["sources"]],
    )


@api_bp.route("/me/academic-context")
@session_only
def my_academic_context():
    """The signed-in student's curriculum position and where it came from."""
    if not current_user.is_student:
        return _error(403, "forbidden", "Academic context is available for student accounts.")
    from biblion.curriculum import student_context as academic_context
    ctx = academic_context.describe_context(current_user)
    return jsonify(
        ok=True,
        department=ctx["department"].name if ctx["department"] else None,
        programme=ctx["programme"].name if ctx["programme"] else None,
        nta_level=ctx["level"].level_number if ctx["level"] else None,
        year_label=ctx["level"].year_label if ctx["level"] else None,
        semester=ctx["semester"].semester_number if ctx["semester"] else None,
        academic_year=ctx["academic_year"].label if ctx["academic_year"] else None,
        source=ctx["source"],
        missing=ctx["missing"],
        modules_from_registration=ctx["modules_from_registration"],
        modules=[{"id": m.id, "code": m.code, "name": m.name} for m in ctx["modules"]],
    )


@api_bp.route("/me/recommendations")
@session_only
def my_recommendations():
    if not current_user.is_student:
        return _error(403, "forbidden", "Recommendations are available for student accounts.")
    from biblion.learning import recommendations
    items = recommendations.curriculum_recommendations(current_user)
    return jsonify(ok=True, note=recommendations.EVIDENCE_NOTE, recommendations=recommendations.to_json(items))
