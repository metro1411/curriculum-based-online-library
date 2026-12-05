"""
routes/lecturer.py
-------------------
The lecturer workspace.

* ``/lecturer/dashboard`` is home: one card per approved module with live
  counts and quick actions, pending/rejected claims, and a type-to-search
  box for claiming more modules.
* ``/lecturer/module/<id>/content`` is the module workspace: resources,
  upload, topics, questions, announcements and students in one place.
* ``/lecturer/upload`` uploads straight into one of the lecturer's approved
  modules (the old department/programme/level/semester wizard redirects here).

Lecturers act only inside modules they are approved for, and change only
resources they uploaded (``biblion.permissions``).
"""

import os
from dataclasses import dataclass
from datetime import datetime

from flask import (
    Blueprint, render_template, request, redirect, url_for, flash, abort, current_app, jsonify,
)
from flask_login import login_required, current_user
from sqlalchemy import case, func
from werkzeug.utils import secure_filename

from biblion.extensions import db
from biblion.models import (
    Module, Resource, ResourceChunk, Semester, NtaLevel, Programme,
    RESOURCE_TYPES, RESOURCE_TYPE_KEYS, LecturerAssignment, Topic, Announcement,
    AcademicQuestion, AcademicYear, QUESTION_STATUSES, QUESTION_STATUS_KEYS,
    TOPIC_CATEGORIES, TOPIC_CATEGORY_KEYS, User, utcnow,
)
from biblion.messaging import announcements
from biblion.learning.insights import file_stats, lecturer_file_stats, lecturer_insights
from biblion.audit import record_audit
from biblion.integrations import webhooks
from biblion.messaging.notifications import notify
from biblion.curriculum.hierarchy import coming_soon_response
from biblion.utils import (
    allowed_file, build_stored_filename, looks_like_claimed_type,
    safe_resource_mime_type,
)
from biblion.files.extract import process_resource_text
from biblion.permissions import can_edit_resource, can_view_module_students
from biblion.files.storage import StorageError, delete_resource_file, stage_uploaded_file

lecturer_bp = Blueprint("lecturer", __name__, url_prefix="/lecturer")

OPEN_QUESTION_STATUSES = ("new", "reviewing")
TOPIC_STATUSES = ("planned", "currently_teaching", "completed", "revision")
SEARCH_LIMIT = 20


@lecturer_bp.before_request
@login_required
def require_lecturer_role():
    if not current_user.is_lecturer:
        abort(403)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _assignments():
    return LecturerAssignment.query.filter_by(
        lecturer_id=current_user.id, status="approved"
    ).all()


def _approved_modules():
    modules = [assignment.module for assignment in _assignments() if assignment.module]
    return sorted(modules, key=lambda module: ((module.code or "~").lower(), module.name.lower()))


def _assigned_module(module_id):
    return (LecturerAssignment.query.filter_by(
        lecturer_id=current_user.id, module_id=module_id, status="approved"
    ).first() is not None)


def _require_module(module_id):
    """The module, or 404 when it does not exist and 403 when it is not yours."""
    module = db.session.get(Module, module_id)
    if module is None:
        abort(404)
    if not _assigned_module(module.id):
        abort(403)
    return module


def _department_id(module):
    return module.semester.nta_level.programme.department_id


def _module_label(module):
    return f"{module.code} · {module.name}" if module.code else module.name


def _wants_json():
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    best = request.accept_mimetypes.best_match(["text/html", "application/json"])
    return best == "application/json" and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]


def _next_url(default):
    """A same-site lecturer page to return to after a form, else ``default``."""
    target = (request.form.get("next") or request.args.get("next") or "").strip()
    if target.startswith("/lecturer/") and not target.startswith("//") and "\\" not in target:
        return target
    return default


def _workspace_url(module_id, tab=None):
    return url_for("lecturer.module_content", module_id=module_id, _anchor=tab)


def _respond(message, category, default_url, *, status=200, **payload):
    """Answer an in-page (AJAX) request with JSON, a normal form with flash + redirect."""
    if _wants_json():
        ok = category != "error"
        return jsonify(ok=ok, message=message, **payload), (status if ok or status != 200 else 400)
    flash(message, category)
    return redirect(_next_url(default_url))


def _module_open(module):
    semester = module.semester
    level = semester.nta_level
    programme = level.programme
    return programme.department.is_active and programme.is_active and level.is_active and semester.is_active


def _class_list(module):
    """Students in this module's class and how the list was worked out."""
    from biblion.models import StudentModuleRegistration
    registrations = (StudentModuleRegistration.query
                     .filter_by(module_id=module.id, status="registered")
                     .join(User, StudentModuleRegistration.student_id == User.id)
                     .filter(User.is_active_account.is_(True))
                     .order_by(User.full_name).all())
    if registrations:
        return [row.student for row in registrations], "registration"
    # Without registration records, the class is everyone placed in the
    # module's semester and academic year.
    query = User.query.filter_by(role="student", semester_id=module.semester_id, is_active_account=True)
    if module.academic_year_id:
        query = query.filter(db.or_(User.academic_year_id == module.academic_year_id,
                                    User.academic_year_id.is_(None)))
    return query.order_by(User.full_name).all(), "semester"


def _grouped(query_columns, module_ids, *filters):
    """{module_id: value} for an aggregate grouped by module."""
    if not module_ids:
        return {}
    column = query_columns[0]
    rows = (db.session.query(column, query_columns[1])
            .filter(column.in_(module_ids), *filters)
            .group_by(column).all())
    return {module_id: value for module_id, value in rows}


def _module_stats(modules):
    """Live counts for each module card and workspace header."""
    ids = [module.id for module in modules]
    resources = _grouped((Resource.module_id, func.count(Resource.id)), ids)
    hidden = _grouped((Resource.module_id, func.count(Resource.id)), ids,
                      Resource.verification_status != "verified")
    topics = _grouped((Topic.module_id, func.count(Topic.id)), ids, Topic.is_published.is_(True))
    questions = _grouped((AcademicQuestion.module_id, func.count(AcademicQuestion.id)), ids,
                         AcademicQuestion.lecturer_id == current_user.id,
                         AcademicQuestion.status.in_(OPEN_QUESTION_STATUSES))
    latest = [
        _grouped((Resource.module_id, func.max(Resource.updated_at)), ids),
        _grouped((Topic.module_id, func.max(Topic.updated_at)), ids),
        _grouped((Announcement.module_id, func.max(Announcement.created_at)), ids),
    ]
    stats = {}
    for module in modules:
        stamps = [source.get(module.id) for source in latest]
        stamps = [stamp for stamp in stamps if isinstance(stamp, datetime)]
        stats[module.id] = {
            "resources": resources.get(module.id, 0),
            "hidden": hidden.get(module.id, 0),
            "topics": topics.get(module.id, 0),
            "questions": questions.get(module.id, 0),
            "students": len(_class_list(module)[0]),
            "updated": max(stamps) if stamps else None,
        }
    return stats


# ---------------------------------------------------------------------------
# Home: approved modules, claims and module search
# ---------------------------------------------------------------------------

def _current_year_id():
    if not current_user.department_id:
        return None
    year = AcademicYear.query.filter_by(
        department_id=current_user.department_id, is_current=True, status="active"
    ).first()
    return year.id if year else None


def _search_claimable(text, limit=SEARCH_LIMIT):
    """Published modules in the lecturer's department (current academic year
    when one is set) matching every word of ``text``."""
    if not current_user.department_id:
        return []
    query = (Module.query
             .join(Semester, Module.semester_id == Semester.id)
             .join(NtaLevel, Semester.nta_level_id == NtaLevel.id)
             .join(Programme, NtaLevel.programme_id == Programme.id)
             .filter(Programme.department_id == current_user.department_id,
                     Module.is_active.is_(True),
                     Module.publication_status == "published"))
    year_id = _current_year_id()
    if year_id:
        query = query.filter(Module.academic_year_id == year_id)
    for word in (text or "").split()[:6]:
        escaped = word.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        like = f"%{escaped}%"
        query = query.filter(db.or_(
            Module.name.ilike(like, escape="\\"),
            Module.code.ilike(like, escape="\\"),
            Programme.name.ilike(like, escape="\\"),
        ))
    return query.order_by(
        Programme.name, NtaLevel.level_number, Semester.semester_number,
        Module.display_order, Module.name,
    ).limit(limit).all()


def _claim_states():
    return {claim.module_id: claim.status
            for claim in LecturerAssignment.query.filter_by(lecturer_id=current_user.id)}


def _module_summary(module, claim_state=None):
    semester = module.semester
    level = semester.nta_level
    return {
        "id": module.id,
        "code": module.code or "",
        "name": module.name,
        "programme": level.programme.name,
        "level": level.label,
        "semester": semester.label,
        "year": module.academic_year.label if module.academic_year else "",
        "claim": claim_state,
    }


@lecturer_bp.route("/dashboard")
def dashboard():
    modules = _approved_modules()
    claims = (LecturerAssignment.query.filter(
        LecturerAssignment.lecturer_id == current_user.id,
        LecturerAssignment.status != "approved",
    ).order_by(LecturerAssignment.created_at.desc()).all())
    search = (request.args.get("q") or "").strip()[:100]
    results = _search_claimable(search) if "q" in request.args else None
    return render_template(
        "lecturer/home.html",
        modules=modules,
        stats=_module_stats(modules),
        claims=claims,
        search=search,
        results=results,
        claim_states=_claim_states(),
        search_limit=SEARCH_LIMIT,
    )


@lecturer_bp.route("/modules/search")
def search_modules():
    """JSON for the claim box: at most ``SEARCH_LIMIT`` published modules."""
    text = (request.args.get("q") or "").strip()[:100]
    limit = max(1, min(request.args.get("limit", SEARCH_LIMIT, type=int) or SEARCH_LIMIT, SEARCH_LIMIT))
    states = _claim_states()
    modules = _search_claimable(text, limit)
    return jsonify(
        ok=True,
        query=text,
        has_department=bool(current_user.department_id),
        modules=[_module_summary(module, states.get(module.id)) for module in modules],
    )


def _submit_claim(module_id):
    module = db.session.get(Module, module_id) if module_id else None
    if (
        not module
        or not module.is_published
        or not current_user.department_id
        or _department_id(module) != current_user.department_id
    ):
        return "Choose a published module from your department.", "error"
    claim = LecturerAssignment.query.filter_by(
        lecturer_id=current_user.id, module_id=module.id
    ).first()
    if claim and claim.status == "approved":
        return f"You already teach {_module_label(module)}.", "info"
    if claim and claim.status == "pending":
        return f"Your claim for {_module_label(module)} is already waiting for approval.", "info"
    if claim is None:
        claim = LecturerAssignment(
            lecturer_id=current_user.id, module_id=module.id, status="pending"
        )
        db.session.add(claim)
    else:
        claim.status = "pending"
        claim.reviewed_by_id = None
        claim.reviewed_at = None
        claim.rejection_reason = None
    db.session.flush()
    heads = User.query.filter_by(
        department_id=current_user.department_id,
        role="department_head",
        is_active_account=True,
    ).all()
    for head in heads:
        notify(
            head,
            "module_claim",
            f"Module claim: {module.code or module.name}",
            f"{current_user.full_name} requested approval to teach {module.name}.",
            target_url="/department/module-claims",
        )
    record_audit(
        "module_claim.submitted", "LecturerAssignment", target_id=claim.id,
        target_label=f"{current_user.full_name} · {module.name}",
        department_id=current_user.department_id,
    )
    db.session.commit()
    return f"Claim for {_module_label(module)} sent to your Head of Department.", "success"


@lecturer_bp.route("/workspace", methods=["GET", "POST"])
def workspace():
    """Kept for old links and forms: claims and module selection land here."""
    if request.method == "GET":
        return redirect(url_for("lecturer.dashboard"))
    if request.form.get("action") == "claim":
        message, category = _submit_claim(request.form.get("module_id", type=int))
        return _respond(message, category, url_for("lecturer.dashboard"))
    module_id = request.form.get("module_id", type=int)
    if not module_id or not _assigned_module(module_id):
        flash("That module is not assigned to your lecturer account.", "error")
        return redirect(url_for("lecturer.dashboard"))
    if request.form.get("destination") == "dashboard":
        return redirect(url_for("lecturer.dashboard"))
    return redirect(url_for("lecturer.module_content", module_id=module_id))


@lecturer_bp.route("/workspace/clear", methods=["POST"])
def clear_workspace():
    return redirect(url_for("lecturer.dashboard"))


@lecturer_bp.route("/module/<int:module_id>/insights")
def module_insights(module_id):
    module = _require_module(module_id)
    days = request.args.get("days", 30, type=int)
    if days not in (7, 30, 90):
        days = 30
    return render_template(
        "lecturer/insights.html", module=module, days=days,
        insights=lecturer_insights(module, lecturer_id=current_user.id, days=days),
        breadcrumbs=_module_crumbs(module, "Insights"),
    )


def _module_crumbs(module, page=None):
    crumbs = [("My modules", url_for("lecturer.dashboard"))]
    if page:
        crumbs += [(module.code or module.name, url_for("lecturer.module_content", module_id=module.id)), (page, None)]
    else:
        crumbs.append((module.code or module.name, None))
    return crumbs


# ---------------------------------------------------------------------------
# Upload: straight into one of the lecturer's approved modules
# ---------------------------------------------------------------------------

def _upload_page(modules, selected=None):
    module_ids = [module.id for module in modules]
    topics = (Topic.query.filter(Topic.module_id.in_(module_ids or [-1]), Topic.is_published.is_(True))
              .order_by(Topic.module_id, Topic.display_order, Topic.id).all())
    return render_template(
        "lecturer/upload.html", modules=modules, selected=selected, topics=topics,
        resource_types=RESOURCE_TYPES,
    )


@lecturer_bp.route("/upload", methods=["GET", "POST"])
def upload():
    modules = [module for module in _approved_modules() if _module_open(module)]
    if request.method == "POST":
        module_id = request.form.get("module_id", type=int)
        module = next((item for item in modules if item.id == module_id), None)
        if module is None:
            return _respond("Choose one of your approved modules.", "error",
                            url_for("lecturer.upload"), status=400, field="module_id")
        return _handle_upload_post(module, url_for("lecturer.upload", module_id=module.id))
    selected = request.args.get("module_id", type=int)
    if selected not in {module.id for module in modules}:
        selected = modules[0].id if len(modules) == 1 else None
    return _upload_page(modules, selected)


# The old curriculum wizard: every step now goes to the direct upload page.
@lecturer_bp.route("/upload/<dept_slug>")
def upload_programmes(dept_slug):
    return redirect(url_for("lecturer.upload"))


@lecturer_bp.route("/upload/<dept_slug>/<prog_slug>")
def upload_levels(dept_slug, prog_slug):
    return redirect(url_for("lecturer.upload"))


@lecturer_bp.route("/upload/<dept_slug>/<prog_slug>/level/<int:level_number>")
def upload_semesters(dept_slug, prog_slug, level_number):
    return redirect(url_for("lecturer.upload"))


@lecturer_bp.route("/upload/<dept_slug>/<prog_slug>/level/<int:level_number>/semester/<int:semester_number>")
def upload_modules(dept_slug, prog_slug, level_number, semester_number):
    return redirect(url_for("lecturer.upload"))


@lecturer_bp.route("/upload/module/<int:module_id>", methods=["GET", "POST"])
def upload_form(module_id):
    module = _require_module(module_id)
    if not _module_open(module):
        return coming_soon_response(
            "lecturer", module.name, "module", url_for("lecturer.dashboard")
        )
    if request.method == "POST":
        return _handle_upload_post(module, _workspace_url(module.id, "upload"))
    modules = [item for item in _approved_modules() if _module_open(item)]
    return _upload_page(modules, module.id)


class ResourceFormError(Exception):
    """A lecturer-correctable problem with the resource form; the message is shown as-is."""

    def __init__(self, message, field=None):
        super().__init__(message)
        self.field = field


@dataclass
class StagedFile:
    stored_filename: str
    original_filename: str
    mime_type: str
    path: str
    size: int
    ext: str


def _read_resource_form(module_id):
    """Parse and validate the fields shared by the create and edit forms."""
    title = " ".join((request.form.get("title") or "").split())[:250]
    external_url = (request.form.get("external_url") or "").strip()[:1000]
    topic_id = request.form.get("topic_id", type=int)
    resource_type = request.form.get("resource_type")
    upload_file = request.files.get("file")

    if not title:
        raise ResourceFormError("Please provide a title for this resource.", "title")
    if external_url and not external_url.startswith(("http://", "https://")):
        raise ResourceFormError("External links must start with http:// or https://", "external_url")
    topic = None
    if topic_id:
        topic = Topic.query.filter_by(id=topic_id, module_id=module_id).first()
        if topic is None:
            raise ResourceFormError("Choose a topic that belongs to this module.", "topic_id")
    return {
        "title": title,
        "description": (request.form.get("description") or "").strip()[:1000],
        "learning_objectives": (request.form.get("learning_objectives") or "").strip()[:4000] or None,
        "lecturer_remarks": (request.form.get("lecturer_remarks") or "").strip()[:4000] or None,
        # None means "not a recognised type"; callers choose the fallback.
        "resource_type": resource_type if resource_type in RESOURCE_TYPE_KEYS else None,
        "topic": topic,
        "external_url": external_url,
        "verified": bool(request.form.get("verified")),
        "file": upload_file if upload_file and upload_file.filename else None,
    }


def _stage_resource_file(upload_file):
    """Validate an uploaded file and store it.

    Raises ResourceFormError for problems the lecturer can fix, and
    StorageError/OSError when storage fails. The caller deletes the staged
    file if a later step fails.
    """
    if not allowed_file(upload_file.filename, current_app.config["ALLOWED_RESOURCE_EXTENSIONS"]):
        raise ResourceFormError(
            "Unsupported file type. Allowed formats: PDF, DOCX, PPTX, TXT, MD, MP4, WEBM.", "file")
    ext = upload_file.filename.rsplit(".", 1)[1].lower()
    if not looks_like_claimed_type(upload_file, ext):
        raise ResourceFormError(
            "This file's contents don't match its extension. Please check the file and try again.", "file")

    stored_filename = build_stored_filename(upload_file.filename)
    mime_type = safe_resource_mime_type(upload_file.filename)
    path = stage_uploaded_file(upload_file, stored_filename, mime_type)
    try:
        size = os.path.getsize(path)
    except OSError:
        delete_resource_file(stored_filename)
        raise
    return StagedFile(
        stored_filename=stored_filename,
        original_filename=secure_filename(upload_file.filename) or upload_file.filename,
        mime_type=mime_type, path=path, size=size, ext=ext,
    )


def _index_resource_text(resource, staged=None):
    """Rebuild the chunks Biblion AI retrieves: the file's text, or the title and
    description for an external link."""
    ResourceChunk.query.filter_by(resource_id=resource.id).delete()
    if staged:
        chunks, resource.text_extraction_status = process_resource_text(staged.path, staged.ext)
    else:
        resource.text_extraction_status = "not_applicable"
        chunks = [" ".join(part for part in (
            f"{resource.title}.", resource.description or "", resource.learning_objectives or "",
        ) if part).strip()] if resource.external_url else []
    for index, chunk in enumerate(chunks):
        db.session.add(ResourceChunk(resource_id=resource.id, chunk_index=index, content=chunk))


def _form_error(message, error_url, field=None):
    if _wants_json():
        return jsonify(ok=False, error=message, field=field), 400
    flash(message, "error")
    return redirect(error_url)


def _handle_upload_post(module, error_url):
    try:
        form = _read_resource_form(module.id)
        if not form["file"] and not form["external_url"]:
            raise ResourceFormError("Choose a file or paste a link.", "file")
        staged = _stage_resource_file(form["file"]) if form["file"] else None
    except ResourceFormError as error:
        return _form_error(str(error), error_url, error.field)
    except (StorageError, OSError):
        current_app.logger.exception("Resource upload could not be persisted.")
        return _form_error("The file could not be stored. Please try again in a moment.", error_url)

    try:
        resource = Resource(
            module_id=module.id,
            topic_id=form["topic"].id if form["topic"] else None,
            title=form["title"],
            description=form["description"],
            learning_objectives=form["learning_objectives"],
            lecturer_remarks=form["lecturer_remarks"],
            resource_type=form["resource_type"] or "other",
            stored_filename=staged.stored_filename if staged else None,
            original_filename=staged.original_filename if staged else None,
            file_size_bytes=staged.size if staged else None,
            mime_type=staged.mime_type if staged else None,
            external_url=form["external_url"] or None,
            uploaded_by_id=current_user.id,
            verification_status="verified" if form["verified"] else "pending",
        )
        db.session.add(resource)
        db.session.flush()
        record_audit(
            "resource.created", "Resource", target_id=resource.id,
            target_label=resource.title,
            department_id=_department_id(module),
            details={
                "module_id": module.id, "module_code": module.code,
                "programme": module.semester.nta_level.programme.name,
                "nta_level": module.semester.nta_level.level_number,
                "semester": module.semester.semester_number,
                "resource_type": resource.resource_type,
                "topic_id": resource.topic_id,
                "verified": resource.is_verified,
            },
        )
        if resource.is_verified:
            record_audit(
                "resource.approved", "Resource", target_id=resource.id, target_label=resource.title,
                department_id=_department_id(module),
            )
        _index_resource_text(resource, staged)
        db.session.commit()
    except Exception:
        db.session.rollback()
        if staged:
            delete_resource_file(staged.stored_filename)
        current_app.logger.exception("Could not publish resource for module %s", module.id)
        return _form_error("We could not save that resource. Nothing was saved; please try again.", error_url)
    webhooks.resource_published(resource)
    state = "published to students" if resource.is_verified else "saved as hidden"
    message = f"“{resource.title}” {state} in {_module_label(module)}."
    flash(message, "success")
    destination = _next_url(_workspace_url(module.id, "resources"))
    if _wants_json():
        return jsonify(ok=True, message=message, redirect=destination, resource_id=resource.id)
    return redirect(destination)


# ---------------------------------------------------------------------------
# Module workspace
# ---------------------------------------------------------------------------

@lecturer_bp.route("/module/<int:module_id>")
def module_home(module_id):
    _require_module(module_id)
    return redirect(url_for("lecturer.module_content", module_id=module_id))


@lecturer_bp.route("/module/<int:module_id>/content", methods=["GET", "POST"])
def module_content(module_id):
    module = _require_module(module_id)
    if request.method == "POST":
        action = request.form.get("action")
        if action == "topic":
            _create_topic(module)
            return redirect(_workspace_url(module.id, "topics"))
        if action == "announcement":
            _publish_announcement_from_form(module)
            return redirect(_workspace_url(module.id, "announcements"))
        return redirect(_workspace_url(module.id))

    students, basis = _class_list(module)
    questions = (AcademicQuestion.query.filter_by(module_id=module.id, lecturer_id=current_user.id)
                 .order_by(case((AcademicQuestion.status == "new", 0),
                                (AcademicQuestion.status == "reviewing", 1), else_=2),
                           AcademicQuestion.updated_at.desc())
                 .limit(30).all())
    can_announce = module.is_published
    return render_template(
        "lecturer/module_content.html", module=module,
        stats=_module_stats([module])[module.id],
        topics=Topic.query.filter_by(module_id=module.id).order_by(
            Topic.display_order, Topic.id
        ).all(),
        topic_categories=TOPIC_CATEGORIES,
        announcements=Announcement.query.filter_by(module_id=module.id).order_by(
            Announcement.is_pinned.desc(), Announcement.created_at.desc()).limit(20).all(),
        resources=Resource.query.filter_by(module_id=module.id).order_by(Resource.created_at.desc()).all(),
        file_stats=lecturer_file_stats(current_user.id, [module.id]),
        resource_types=RESOURCE_TYPES,
        students=students, basis=basis,
        questions=questions, statuses=QUESTION_STATUSES,
        can_announce=can_announce, can_upload=_module_open(module),
        title_max=announcements.TITLE_MAX, body_max=announcements.BODY_MAX,
        breadcrumbs=_module_crumbs(module),
    )


def _create_topic(module):
    title = " ".join((request.form.get("title") or "").split())[:200]
    category = request.form.get("category") or "concept"
    if not title:
        flash("Enter a topic title.", "error")
        return
    if category not in TOPIC_CATEGORY_KEYS:
        flash("Choose a valid topic category.", "error")
        return
    next_order = (db.session.query(db.func.max(Topic.display_order))
                  .filter_by(module_id=module.id).scalar() or 0) + 1
    status = request.form.get("status")
    db.session.add(Topic(
        module_id=module.id, title=title,
        category=category,
        unit_label=(request.form.get("unit_label") or "").strip()[:100] or None,
        learning_outcome=(request.form.get("learning_outcome") or "").strip()[:2000] or None,
        description=(request.form.get("description") or "").strip()[:4000] or None,
        status=status if status in TOPIC_STATUSES else "planned",
        is_published=bool(request.form.get("is_published")),
        display_order=next_order,
    ))
    record_audit(
        "topic.created", "Topic", target_label=title,
        department_id=_department_id(module),
        details={"module_id": module.id, "category": category},
    )
    db.session.commit()
    flash("Topic added.", "success")


def _module_topic_or_404(module_id, topic_id):
    _require_module(module_id)
    return Topic.query.filter_by(id=topic_id, module_id=module_id).first_or_404()


@lecturer_bp.route("/module/<int:module_id>/topics/<int:topic_id>/delete", methods=["POST"])
def delete_topic(module_id, topic_id):
    topic = _module_topic_or_404(module_id, topic_id)
    topic.is_published = False
    topic.status = "archived"
    record_audit(
        "topic.archived", "Topic", target_id=topic.id, target_label=topic.title,
        department_id=_department_id(topic.module),
    )
    db.session.commit()
    flash("Topic archived. Its resources and history were kept.", "info")
    return redirect(_workspace_url(module_id, "topics"))


@lecturer_bp.route("/module/<int:module_id>/topics/<int:topic_id>/restore", methods=["POST"])
def restore_topic(module_id, topic_id):
    topic = _module_topic_or_404(module_id, topic_id)
    topic.is_published = True
    if topic.status == "archived":
        topic.status = "planned"
    record_audit(
        "topic.restored", "Topic", target_id=topic.id, target_label=topic.title,
        department_id=_department_id(topic.module),
        details={"status": topic.status, "published": True},
    )
    db.session.commit()
    flash("Topic restored and visible to students.", "success")
    return redirect(_workspace_url(module_id, "topics"))


@lecturer_bp.route("/module/<int:module_id>/topics/<int:topic_id>/move", methods=["POST"])
def move_topic(module_id, topic_id):
    topic = _module_topic_or_404(module_id, topic_id)
    direction = request.form.get("direction")
    if direction not in {"up", "down"}:
        abort(400)
    topics = Topic.query.filter_by(module_id=module_id).order_by(
        Topic.display_order, Topic.id
    ).all()
    current_index = next(index for index, item in enumerate(topics) if item.id == topic.id)
    target_index = current_index - 1 if direction == "up" else current_index + 1
    if not 0 <= target_index < len(topics):
        return _respond("That topic is already at the edge of the list.", "info",
                        _workspace_url(module_id, "topics"))
    topics.insert(target_index, topics.pop(current_index))
    for index, item in enumerate(topics, start=1):
        item.display_order = index
    record_audit(
        "topic.reordered", "Topic", target_id=topic.id, target_label=topic.title,
        department_id=_department_id(topic.module),
        details={"direction": direction, "display_order": target_index + 1},
    )
    db.session.commit()
    return _respond("Topic order updated.", "success", _workspace_url(module_id, "topics"),
                    order=[item.id for item in topics])


@lecturer_bp.route("/module/<int:module_id>/topics/<int:topic_id>/update", methods=["POST"])
def update_topic(module_id, topic_id):
    topic = _module_topic_or_404(module_id, topic_id)
    title = " ".join((request.form.get("title") or "").split())[:200]
    status = request.form.get("status") or "planned"
    category = request.form.get("category") or "concept"
    if not title:
        flash("A topic title is required.", "error")
    elif status not in TOPIC_STATUSES:
        flash("Choose a valid topic status.", "error")
    elif category not in TOPIC_CATEGORY_KEYS:
        flash("Choose a valid topic category.", "error")
    else:
        topic.title = title
        topic.category = category
        topic.unit_label = (request.form.get("unit_label") or "").strip()[:100] or None
        topic.learning_outcome = (request.form.get("learning_outcome") or "").strip()[:2000] or None
        topic.description = (request.form.get("description") or "").strip()[:4000] or None
        topic.status = status
        topic.is_published = bool(request.form.get("is_published"))
        record_audit(
            "topic.updated", "Topic", target_id=topic.id, target_label=topic.title,
            department_id=_department_id(topic.module),
            details={
                "category": topic.category,
                "status": topic.status,
                "published": topic.is_published,
            },
        )
        db.session.commit()
        flash("Topic saved.", "success")
    return redirect(_workspace_url(module_id, "topics"))


def _publish_announcement_from_form(module):
    try:
        announcement = announcements.publish(
            module, current_user,
            request.form.get("title"), request.form.get("body"),
            pinned=bool(request.form.get("is_pinned")),
            email=bool(request.form.get("send_email")),
        )
        db.session.commit()
    except announcements.AnnouncementError as error:
        db.session.rollback()
        flash(str(error), "error")
        return None
    reach = announcement.recipient_count
    flash(
        f"Announcement sent to {reach} student{'' if reach == 1 else 's'} in {module.code or module.name}.",
        "success",
    )
    return announcement


@lecturer_bp.route("/announcements", methods=["GET", "POST"])
def announcements_page():
    channels, blocked = announcements.lecturer_channels(current_user)
    modules = [channel["module"] for channel in channels]
    module_ids = [module.id for module in modules]
    if request.method == "POST":
        module_id = request.form.get("module_id", type=int)
        if module_id not in module_ids:
            flash("Choose one of your approved, published modules.", "error")
        else:
            _publish_announcement_from_form(db.session.get(Module, module_id))
        return redirect(url_for("lecturer.announcements_page", module_id=module_id or None))

    selected_module_id = request.args.get("module_id", type=int)
    shown_ids = [selected_module_id] if selected_module_id in module_ids else module_ids
    return render_template(
        "lecturer/announcements.html",
        channels=channels,
        blocked=blocked,
        modules=modules,
        selected_module_id=selected_module_id if selected_module_id in module_ids else None,
        announcements=announcements.for_modules(shown_ids),
        title_max=announcements.TITLE_MAX,
        body_max=announcements.BODY_MAX,
    )


@lecturer_bp.route("/module/<int:module_id>/announcements/<int:announcement_id>/delete", methods=["POST"])
def delete_announcement(module_id, announcement_id):
    _require_module(module_id)
    announcement = Announcement.query.filter_by(id=announcement_id, module_id=module_id).first_or_404()
    announcements.remove(announcement, current_user)
    db.session.commit()
    flash("Announcement removed.", "info")
    if request.form.get("return_to") == "announcements":
        return redirect(url_for("lecturer.announcements_page"))
    return redirect(_workspace_url(module_id, "announcements"))


# ---------------------------------------------------------------------------
# Resource management
# ---------------------------------------------------------------------------

@lecturer_bp.route("/resources")
def manage_resources():
    modules = _approved_modules()
    module_ids = [module.id for module in modules]
    query = Resource.query.filter(Resource.module_id.in_(module_ids or [-1]))

    search = (request.args.get("q") or "").strip()[:100]
    if search:
        like = f"%{search}%"
        query = query.filter(db.or_(Resource.title.ilike(like), Resource.description.ilike(like)))

    module_id = request.args.get("module_id", type=int)
    if module_id in module_ids:
        query = query.filter_by(module_id=module_id)
    else:
        module_id = None

    resource_type = request.args.get("type") or ""
    if resource_type in RESOURCE_TYPE_KEYS:
        query = query.filter_by(resource_type=resource_type)

    status = request.args.get("status") or ""
    if status in ("verified", "pending"):
        query = query.filter_by(verification_status=status)

    resources = query.order_by(Resource.created_at.desc()).limit(500).all()

    return render_template(
        "lecturer/manage_resources.html",
        resources=resources, modules=modules, resource_types=RESOURCE_TYPES,
        file_stats=file_stats([r.id for r in resources if r.uploaded_by_id == current_user.id]),
        search=search, selected_module_id=module_id, selected_type=resource_type,
        selected_status=status,
    )


def _own_resource_or_abort(resource_id):
    resource = db.get_or_404(Resource, resource_id)
    if not can_edit_resource(current_user, resource):
        abort(403)
    return resource


@lecturer_bp.route("/resources/<int:resource_id>/visibility", methods=["POST"])
def resource_visibility(resource_id):
    """Publish (visible to students) or hide one of your resources."""
    resource = _own_resource_or_abort(resource_id)
    wanted = request.form.get("published")
    if wanted not in {"0", "1"}:
        wanted = "0" if resource.is_verified else "1"
    publish = wanted == "1"
    default = _workspace_url(resource.module_id, "resources")
    if publish == resource.is_verified:
        return _respond("No change.", "info", default, published=publish)
    resource.verification_status = "verified" if publish else "pending"
    record_audit(
        "resource.approved" if publish else "resource.hidden", "Resource",
        target_id=resource.id, target_label=resource.title,
        department_id=_department_id(resource.module),
    )
    db.session.commit()
    webhooks.resource_published(resource)
    message = (f"“{resource.title}” is now visible to students." if publish
               else f"“{resource.title}” is hidden from students.")
    return _respond(message, "success", default, published=publish)


@lecturer_bp.route("/resources/<int:resource_id>/edit", methods=["GET", "POST"])
def edit_resource(resource_id):
    resource = _own_resource_or_abort(resource_id)

    if request.method == "POST":
        return _handle_edit_post(resource)

    return render_template(
        "lecturer/edit_resource.html", resource=resource, resource_types=RESOURCE_TYPES,
        topics=Topic.query.filter_by(module_id=resource.module_id, is_published=True)
        .order_by(Topic.display_order).all(),
        next_url=_next_url(""),
        breadcrumbs=_module_crumbs(resource.module, "Edit resource"),
    )


def _handle_edit_post(resource):
    redirect_back = url_for("lecturer.edit_resource", resource_id=resource.id, next=_next_url("") or None)
    staged = None
    try:
        form = _read_resource_form(resource.module_id)
        if form["file"]:
            staged = _stage_resource_file(form["file"])
    except ResourceFormError as error:
        return _form_error(str(error), redirect_back, error.field)
    except (StorageError, OSError):
        current_app.logger.exception("Replacement file for resource %s could not be stored", resource.id)
        return _form_error("The new file could not be stored. Your existing version is unchanged; please try again.",
                           redirect_back)

    replaced_filename = None
    try:
        was_verified = resource.is_verified
        resource.title = form["title"]
        resource.description = form["description"]
        resource.learning_objectives = form["learning_objectives"]
        resource.lecturer_remarks = form["lecturer_remarks"]
        resource.topic_id = form["topic"].id if form["topic"] else None
        resource.resource_type = form["resource_type"] or resource.resource_type
        resource.verification_status = "verified" if form["verified"] else "pending"
        if staged:
            replaced_filename = resource.stored_filename
            resource.stored_filename = staged.stored_filename
            resource.original_filename = staged.original_filename
            resource.file_size_bytes = staged.size
            resource.mime_type = staged.mime_type
            resource.external_url = None
            _index_resource_text(resource, staged)
        elif form["external_url"] and not resource.stored_filename:
            resource.external_url = form["external_url"]
            _index_resource_text(resource)
        elif resource.external_url and not resource.stored_filename:
            # Metadata feeds retrieval; refresh link-only resources' index text.
            _index_resource_text(resource)
        record_audit(
            "resource.updated", "Resource", target_id=resource.id,
            target_label=resource.title,
            department_id=_department_id(resource.module),
            details={"resource_type": resource.resource_type, "topic_id": resource.topic_id},
        )
        if resource.is_verified and not was_verified:
            record_audit(
                "resource.approved", "Resource", target_id=resource.id, target_label=resource.title,
                department_id=_department_id(resource.module),
            )
        db.session.commit()
    except Exception:
        db.session.rollback()
        if staged:
            delete_resource_file(staged.stored_filename)
        current_app.logger.exception("Could not update resource %s", resource.id)
        return _form_error("The resource could not be updated. Your existing version is unchanged; please try again.",
                           redirect_back)
    webhooks.resource_published(resource, was_verified=was_verified)
    # Remove the old file only after the new version is committed.
    if replaced_filename:
        _remove_file_quietly(replaced_filename)
    flash("Resource saved.", "success")
    return redirect(_next_url(_workspace_url(resource.module_id, "resources")))


def _remove_file_quietly(stored_filename):
    try:
        delete_resource_file(stored_filename)
    except Exception:  # the record is already gone; a stray file is harmless
        current_app.logger.exception("Could not remove stored file %s", stored_filename)


@lecturer_bp.route("/resources/<int:resource_id>/delete", methods=["POST"])
def delete_resource(resource_id):
    resource = _own_resource_or_abort(resource_id)
    title = resource.title
    stored_filename = resource.stored_filename
    module_id = resource.module_id
    department_id = _department_id(resource.module)
    try:
        record_audit(
            "resource.deleted", "Resource", target_id=resource.id, target_label=title,
            department_id=department_id,
        )
        db.session.delete(resource)
        db.session.commit()
    except Exception:
        db.session.rollback()
        current_app.logger.exception("Could not delete resource %s", resource_id)
        return _respond("The resource could not be deleted. Please try again.", "error",
                        url_for("lecturer.manage_resources"), status=500)
    if stored_filename:
        _remove_file_quietly(stored_filename)
    return _respond(f"“{title}” deleted.", "info",
                    url_for("lecturer.manage_resources"), module_id=module_id)


# ---------------------------------------------------------------------------
# Anonymous student questions
# ---------------------------------------------------------------------------

@lecturer_bp.route("/questions")
def questions():
    modules = _approved_modules()
    module_ids = [module.id for module in modules]
    base = AcademicQuestion.query.filter(
        AcademicQuestion.lecturer_id == current_user.id,
        AcademicQuestion.module_id.in_(module_ids or [-1]),
    )
    module_id = request.args.get("module_id", type=int)
    if module_id in module_ids:
        base = base.filter_by(module_id=module_id)
    else:
        module_id = None
    status = request.args.get("status") or ""
    if status == "open":
        query = base.filter(AcademicQuestion.status.in_(OPEN_QUESTION_STATUSES))
    elif status in QUESTION_STATUS_KEYS:
        query = base.filter_by(status=status)
    else:
        status = ""
        query = base
    items = query.order_by(
        case((AcademicQuestion.status == "new", 0),
             (AcademicQuestion.status == "reviewing", 1), else_=2),
        AcademicQuestion.updated_at.desc(),
    ).limit(200).all()
    counts = dict(base.with_entities(AcademicQuestion.status, func.count(AcademicQuestion.id))
                  .group_by(AcademicQuestion.status).all())
    status_counts = {key: counts.get(key, 0) for key, _label in QUESTION_STATUSES}
    status_counts["open"] = sum(status_counts[key] for key in OPEN_QUESTION_STATUSES)
    return render_template(
        "lecturer/questions.html",
        questions=items,
        modules=modules,
        statuses=QUESTION_STATUSES,
        selected_status=status,
        selected_module_id=module_id,
        status_counts=status_counts,
    )


@lecturer_bp.route("/questions/<int:question_id>/respond", methods=["POST"])
def respond_to_question(question_id):
    question = AcademicQuestion.query.filter_by(
        id=question_id, lecturer_id=current_user.id
    ).first_or_404()
    if not _assigned_module(question.module_id):
        abort(403)
    default = url_for("lecturer.questions", module_id=question.module_id)
    status = request.form.get("status") or ""
    answer = (request.form.get("answer") or "").strip()[:4000]
    if status not in QUESTION_STATUS_KEYS:
        return _respond("Choose a valid question status.", "error", default, status=400)
    if status == "answered" and len(answer) < 3:
        return _respond("Write an answer before marking the question as answered.", "error", default,
                        status=400, field="answer")
    if status == "will_address_in_class" and not answer:
        answer = "Your lecturer has marked this topic for explanation in class."
    question.status = status
    question.answer = answer or question.answer
    if status in {"answered", "will_address_in_class"}:
        question.responded_at = utcnow()
    if status == "closed":
        question.closed_at = utcnow()
    notify(
        question.student,
        "academic_question_update",
        f"Update for private question {question.anonymous_ref}",
        f"Your lecturer changed the question status to “{question.status_label}”. "
        "Sign in to read the private response.",
        target_url=f"/questions#{question.anonymous_ref}",
    )
    record_audit(
        "academic_question.status_updated", "AcademicQuestion",
        target_id=question.anonymous_ref, target_label=question.subject,
        department_id=_department_id(question.module),
        details={"status": status},
    )
    db.session.commit()
    return _respond(f"{question.anonymous_ref} updated. The student stays anonymous.", "success", default,
                    status_key=question.status, status_label=question.status_label,
                    answer=question.answer or "")


# ---------------------------------------------------------------------------
# Registered students for a taught module
# ---------------------------------------------------------------------------

@lecturer_bp.route("/module/<int:module_id>/students")
def module_students(module_id):
    module = db.get_or_404(Module, module_id)
    if not can_view_module_students(current_user, module):
        abort(403)
    students, basis = _class_list(module)
    return render_template(
        "lecturer/module_students.html", module=module, students=students, basis=basis,
        insights=lecturer_insights(module, lecturer_id=current_user.id, days=30),
        breadcrumbs=_module_crumbs(module, "Students"),
    )


# Old endpoint name (still listed in curriculum.hierarchy breadcrumbs).
lecturer_bp.add_url_rule("/upload", endpoint="upload_departments", view_func=upload, methods=["GET", "POST"])
