"""Private account settings, goals, low-data preference and profile photo handling."""

import io
import json
import mimetypes
import secrets

from flask import (
    Blueprint, abort, current_app, flash, redirect, render_template, request, send_file, session, url_for,
)
from flask_login import current_user, login_required, logout_user

from biblion.audit import record_audit
from biblion.extensions import db
from biblion.models import (
    AcademicQuestion, AIAnswerFeedback, AIConversation, Announcement, AuditLog, Download,
    LearningEvent, LecturerAssignment, LecturerRequest, Notification, Resource, ResourceStudySession,
    ResourceView, SavedItem, StudentAcademicContext, StudentModuleRegistration, StudentPreference,
    User, utcnow,
)
from biblion.files.storage import StorageError, delete_resource_file, read_file_bytes, stage_uploaded_file


profile_bp = Blueprint("profile", __name__, url_prefix="/profile")
_ALLOWED_PHOTO_EXTENSIONS = {"jpg", "jpeg", "png", "webp"}
_MAX_PHOTO_SIZE = 2 * 1024 * 1024


def _preference():
    preference = StudentPreference.query.filter_by(student_id=current_user.id).first()
    if preference is None:
        preference = StudentPreference(student_id=current_user.id)
        db.session.add(preference)
    return preference


@profile_bp.route("", methods=["GET", "POST"])
@login_required
def settings():
    preference = _preference() if current_user.is_student else None
    if request.method == "POST":
        action = request.form.get("action")
        if action == "password":
            current_password = request.form.get("current_password") or ""
            new_password = request.form.get("new_password") or ""
            confirm_password = request.form.get("confirm_password") or ""
            if not current_user.check_password(current_password):
                flash("Your current password is incorrect.", "error")
            elif len(new_password) < 12:
                flash("Use a new password of at least 12 characters.", "error")
            elif new_password != confirm_password:
                flash("Password confirmation does not match.", "error")
            else:
                current_user.set_password(new_password)
                db.session.commit()
                flash("Your password has been updated.", "success")
            return redirect(url_for("profile.settings"))

        full_name = " ".join((request.form.get("full_name") or "").split())
        if not 3 <= len(full_name) <= 150:
            flash("Enter your full name.", "error")
            return redirect(url_for("profile.settings"))
        current_user.full_name = full_name
        if preference:
            weekly_goal = request.form.get("weekly_goal_minutes", type=int) or preference.weekly_goal_minutes
            if not 15 <= weekly_goal <= 1200:
                flash("Choose a weekly goal between 15 and 1,200 minutes.", "error")
                return redirect(url_for("profile.settings"))
            preference.weekly_goal_minutes = weekly_goal
            preference.learning_goal = (request.form.get("learning_goal") or "").strip()[:220] or None
            preference.data_saver = bool(request.form.get("data_saver"))
            reminder_frequency = request.form.get("reminder_frequency") or "daily"
            if reminder_frequency not in {"daily", "weekly", "off"}:
                reminder_frequency = "daily"
            preference.reminder_frequency = reminder_frequency
            preference.optional_emails = bool(request.form.get("optional_emails"))

        photo = request.files.get("profile_photo")
        if photo and photo.filename:
            extension = photo.filename.rsplit(".", 1)[-1].lower() if "." in photo.filename else ""
            if extension not in _ALLOWED_PHOTO_EXTENSIONS:
                flash("Use a JPG, PNG or WebP profile photo.", "error")
                return redirect(url_for("profile.settings"))
            # Browser uploads do not consistently expose content_length. Measure
            # the stream as well so oversized profile images are always rejected.
            photo.stream.seek(0, 2)
            uploaded_size = photo.stream.tell()
            photo.stream.seek(0)
            if uploaded_size > _MAX_PHOTO_SIZE:
                flash("Profile photos must be 2 MB or smaller.", "error")
                return redirect(url_for("profile.settings"))
            stored_filename = f"profile-{current_user.id}-{secrets.token_hex(10)}.{extension}"
            try:
                stage_uploaded_file(photo, stored_filename, mimetypes.guess_type(photo.filename)[0] or "image/jpeg")
            except StorageError:
                flash("Your profile photo could not be saved right now. Please try again.", "error")
                return redirect(url_for("profile.settings"))
            previous = current_user.profile_photo_filename
            current_user.profile_photo_filename = stored_filename
            current_user.profile_photo_mime_type = mimetypes.guess_type(photo.filename)[0] or "image/jpeg"
            if previous:
                delete_resource_file(previous)

        db.session.commit()
        flash("Profile saved.", "success")
        return redirect(url_for("profile.settings"))
    return render_template("profile/settings.html", preference=preference)


@profile_bp.route("/photo")
@login_required
def photo():
    if not current_user.profile_photo_filename:
        abort(404)
    try:
        content = read_file_bytes(current_user.profile_photo_filename)
    except (FileNotFoundError, StorageError):
        abort(404)
    response = send_file(io.BytesIO(content), mimetype=current_user.profile_photo_mime_type or "image/jpeg",
                         conditional=True, max_age=3600)
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


# ---------------------------------------------------------------------------
# Your data: self-service export and deletion (PDPA 2022)
# ---------------------------------------------------------------------------

def _iso(value):
    return value.isoformat() if value else None


def _module_label(module):
    if module is None:
        return None
    return f"{module.code} {module.name}" if module.code else module.name


def export_user_data(user):
    """Everything stored about ``user`` that belongs to them, as plain JSON types.

    Only rows keyed to this user are read. Other people's names never appear:
    lecturers' replies to a student's question are included, lecturers see
    students' questions by reference only.
    """
    data = {
        "exported_at": _iso(utcnow()),
        "account": {
            "full_name": user.full_name,
            "email": user.email,
            "registration_number": user.registration_number,
            "role": user.role,
            "account_status": user.account_status,
            "department": user.department.name if user.department else None,
            "programme": user.programme.name if user.programme else None,
            "level": user.nta_level.label if user.nta_level else None,
            "semester": user.semester.label if user.semester else None,
            "academic_year": user.academic_year.label if user.academic_year else None,
            "has_profile_photo": bool(user.profile_photo_filename),
            "created_at": _iso(user.created_at),
        },
    }
    preference = StudentPreference.query.filter_by(student_id=user.id).first()
    if preference:
        data["preferences"] = {
            "weekly_goal_minutes": preference.weekly_goal_minutes,
            "learning_goal": preference.learning_goal,
            "data_saver": preference.data_saver,
            "reminder_frequency": preference.reminder_frequency,
            "optional_emails": preference.optional_emails,
        }
    context = StudentAcademicContext.query.filter_by(student_id=user.id).first()
    if context:
        data["academic_context"] = {"source": context.source, "last_synced_at": _iso(context.last_synced_at)}
    data["module_registrations"] = [
        {"module": _module_label(row.module), "source": row.source, "status": row.status}
        for row in StudentModuleRegistration.query.filter_by(student_id=user.id)
    ]
    data["files_opened"] = [
        {"resource_id": row.resource_id, "title": row.resource.title if row.resource else None,
         "opened_at": _iso(row.viewed_at)}
        for row in ResourceView.query.filter_by(student_id=user.id).order_by(ResourceView.viewed_at)
    ]
    data["downloads"] = [
        {"resource_id": row.resource_id, "title": row.resource.title if row.resource else None,
         "downloaded_at": _iso(row.downloaded_at)}
        for row in Download.query.filter_by(student_id=user.id).order_by(Download.downloaded_at)
    ]
    data["saved"] = [
        {"resource_id": row.resource_id, "label": row.label, "saved_at": _iso(row.created_at)}
        for row in SavedItem.query.filter_by(student_id=user.id).order_by(SavedItem.created_at)
    ]
    data["study_activity"] = [
        {"type": row.event_type, "module": _module_label(row.module), "topic": row.topic.title if row.topic else None,
         "minutes": row.duration_minutes, "detail": row.detail, "at": _iso(row.created_at)}
        for row in LearningEvent.query.filter_by(student_id=user.id).order_by(LearningEvent.created_at)
    ]
    data["reading_sessions"] = [
        {"resource_id": row.resource_id, "active_seconds": row.active_seconds, "started_at": _iso(row.started_at)}
        for row in ResourceStudySession.query.filter_by(student_id=user.id).order_by(ResourceStudySession.started_at)
    ]
    data["study_assistant_chats"] = [
        {"title": chat.title, "module": _module_label(chat.module), "created_at": _iso(chat.created_at),
         "messages": [{"role": m.role, "text": m.content, "at": _iso(m.created_at)} for m in chat.messages]}
        for chat in AIConversation.query.filter_by(student_id=user.id).order_by(AIConversation.created_at)
    ]
    data["answer_ratings"] = [
        {"rating": row.rating, "unclear": row.is_unclear, "note": row.note, "at": _iso(row.created_at)}
        for row in AIAnswerFeedback.query.filter_by(student_id=user.id)
    ]
    data["questions_to_lecturers"] = [
        {"reference": q.anonymous_ref, "module": _module_label(q.module), "subject": q.subject, "question": q.body,
         "status": q.status, "reply": q.answer, "asked_at": _iso(q.created_at)}
        for q in AcademicQuestion.query.filter_by(student_id=user.id).order_by(AcademicQuestion.created_at)
    ]
    if not user.is_student:
        data["uploaded_files"] = [
            {"id": r.id, "title": r.title, "module": _module_label(r.module), "type": r.resource_type,
             "file_name": r.original_filename, "link": r.external_url, "status": r.verification_status,
             "uploaded_at": _iso(r.created_at)}
            for r in Resource.query.filter_by(uploaded_by_id=user.id).order_by(Resource.created_at)
        ]
        data["teaching_assignments"] = [
            {"module": _module_label(a.module), "status": a.status, "since": _iso(a.created_at)}
            for a in LecturerAssignment.query.filter_by(lecturer_id=user.id)
        ]
        data["announcements"] = [
            {"title": a.title, "module": _module_label(a.module), "posted_at": _iso(a.created_at)}
            for a in Announcement.query.filter_by(author_id=user.id).order_by(Announcement.created_at)
        ]
        request_row = LecturerRequest.query.filter_by(user_id=user.id).first()
        if request_row:
            data["registration_request"] = {"status": request_row.status, "note": request_row.note,
                                            "submitted_at": _iso(request_row.created_at)}
        data["actions_logged"] = [
            {"action": row.action, "target": row.target_type, "label": row.target_label, "at": _iso(row.created_at)}
            for row in AuditLog.query.filter_by(actor_id=user.id).order_by(AuditLog.created_at)
        ]
    data["notifications"] = [
        {"title": n.title, "body": n.body, "read": n.is_read, "at": _iso(n.created_at)}
        for n in Notification.query.filter_by(user_id=user.id).order_by(Notification.created_at)
    ]
    return data


@profile_bp.route("/export")
@login_required
def export_data():
    payload = json.dumps(export_user_data(current_user), ensure_ascii=False, indent=2)
    record_audit("account.exported", "User", target_id=current_user.id)
    db.session.commit()
    filename = f"biblion-data-{utcnow().strftime('%Y%m%d')}.json"
    response = send_file(io.BytesIO(payload.encode("utf-8")), mimetype="application/json",
                         as_attachment=True, download_name=filename, max_age=0)
    response.headers["Cache-Control"] = "no-store"
    return response


# Roles a department or the whole institution cannot be left without.
_KEEP_ONE = {"department_head", "admin"}


def _last_of_role(user):
    if user.role not in _KEEP_ONE:
        return False
    others = User.query.filter(
        User.id != user.id, User.role == user.role,
        User.is_active_account.is_(True), User.account_status == "active",
    )
    if user.role == "department_head":
        others = others.filter(User.department_id == user.department_id)
    return others.count() == 0


def delete_account(user):
    """Delete personal data and anonymise the user row.

    The row itself stays (as "Deleted user") so lecturer files, answered
    questions, announcements and audit entries keep valid references.
    """
    user_id = user.id
    conversation_ids = [row.id for row in AIConversation.query.filter_by(student_id=user_id)]
    SavedItem.query.filter(db.or_(
        SavedItem.student_id == user_id,
        SavedItem.conversation_id.in_(conversation_ids or [-1]),
    )).delete(synchronize_session=False)
    AIAnswerFeedback.query.filter_by(student_id=user_id).delete(synchronize_session=False)
    for chat in AIConversation.query.filter_by(student_id=user_id).all():
        db.session.delete(chat)  # messages cascade
    for model, column in (
        (ResourceView, ResourceView.student_id), (Download, Download.student_id),
        (LearningEvent, LearningEvent.student_id), (ResourceStudySession, ResourceStudySession.student_id),
        (StudentPreference, StudentPreference.student_id), (Notification, Notification.user_id),
        (StudentAcademicContext, StudentAcademicContext.student_id),
        (StudentModuleRegistration, StudentModuleRegistration.student_id),
        (LecturerAssignment, LecturerAssignment.lecturer_id),
    ):
        model.query.filter(column == user_id).delete(synchronize_session=False)
    LecturerRequest.query.filter_by(user_id=user_id).update(
        {"note": None, "teaching_interest": None}, synchronize_session=False)
    AuditLog.query.filter_by(actor_id=user_id).update({"ip_address": None}, synchronize_session=False)

    photo = user.profile_photo_filename
    user.full_name = "Deleted user"
    user.email = f"deleted-{user_id}@deleted.invalid"
    user.username = None
    user.registration_number = None
    user.set_password(secrets.token_urlsafe(32))
    user.account_status = "deleted"
    user.is_active_account = False
    user.deactivated_at = utcnow()
    user.profile_photo_filename = None
    user.profile_photo_mime_type = None
    user.department_id = user.programme_id = user.nta_level_id = None
    user.semester_id = user.academic_year_id = None
    record_audit("account.deleted", "User", target_id=user_id, target_label="Deleted user", actor=None)
    return photo


@profile_bp.route("/delete", methods=["POST"])
@login_required
def delete():
    if not current_user.check_password(request.form.get("password") or ""):
        flash("That password is incorrect. Your account was not deleted.", "error")
        return redirect(url_for("profile.settings", _anchor="your-data"))
    if _last_of_role(current_user):
        flash("You're the only active account with this role. Ask for a replacement to be set up first.", "error")
        return redirect(url_for("profile.settings", _anchor="your-data"))
    user = current_user._get_current_object()
    photo = delete_account(user)
    db.session.commit()
    if photo:
        try:
            delete_resource_file(photo)
        except StorageError:
            current_app.logger.warning("Profile photo of deleted account %s not removed", user.id)
    logout_user()
    session.clear()
    flash("Your account and personal data were deleted.", "info")
    response = redirect(url_for("main.landing"))
    # Remove offline copies this browser holds for the account.
    response.headers["Clear-Site-Data"] = '"cache"'
    return response
