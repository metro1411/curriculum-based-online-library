"""Request-level behaviour shared by every page: errors, maintenance, headers, health."""

from __future__ import annotations

from flask import flash, g, jsonify, redirect, render_template, request, url_for
from flask_login import current_user, logout_user
from sqlalchemy.exc import SQLAlchemyError

from biblion import database
from biblion.extensions import db, login_manager

# Paths that never need the database.
_DB_FREE_PREFIXES = ("/static/", "/health", "/sw.js", "/offline")


def _maintenance():
    g.db_unavailable = True
    # Render as a visitor: loading the signed-in user would query the database again.
    g._login_user = login_manager.anonymous_user()
    response = render_template("errors/maintenance.html")
    return response, 503, {"Retry-After": "30", "Cache-Control": "no-store"}


_RECONNECTING = "Biblion is reconnecting to its database. Try again shortly."


def _wants_json():
    """API calls and in-page (AJAX) requests get JSON errors instead of an HTML page."""
    if request.path.startswith("/api/") or request.is_json:
        return True
    if request.method != "GET" and ("X-CSRFToken" in request.headers or request.path.startswith("/ai/")):
        return True
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return True
    best = request.accept_mimetypes.best_match(["text/html", "application/json"])
    return best == "application/json" and request.accept_mimetypes[best] > request.accept_mimetypes["text/html"]


def _unavailable():
    if _wants_json():
        return jsonify(ok=False, error=_RECONNECTING), 503, {"Retry-After": "30", "Cache-Control": "no-store"}
    return _maintenance()


def register(app):
    @app.before_request
    def database_gate():
        if request.path.startswith(_DB_FREE_PREFIXES):
            return None
        if not database.is_ready(app):
            if not database.prepare(app):
                return _unavailable()
        elif database.cooling_down(app):
            return _unavailable()
        return None

    @app.before_request
    def reject_deactivated_session():
        if getattr(g, "db_unavailable", False) or request.path.startswith(_DB_FREE_PREFIXES):
            return None
        if current_user.is_authenticated and not current_user.is_active_account:
            logout_user()
            flash("Your account is not active. Please contact your department.", "warning")
            return redirect(url_for("auth.login"))
        return None

    @app.errorhandler(403)
    def forbidden(_error):
        return render_template("errors/403.html"), 403

    @app.errorhandler(404)
    def not_found(_error):
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error="Not found.", code="not_found"), 404
        return render_template("errors/404.html"), 404

    @app.errorhandler(413)
    def too_large(_error):
        limit = app.config["MAX_CONTENT_LENGTH"] // (1024 * 1024)
        if _wants_json():
            return jsonify(ok=False, error=f"That file is too large. The limit is {limit} MB."), 413
        flash(f"That file is too large. The maximum upload size is {limit} MB.", "error")
        return redirect(request.referrer or url_for("main.landing"))

    @app.errorhandler(SQLAlchemyError)
    def database_error(error):
        db.session.rollback()
        if database.is_unavailable_error(error):
            app.logger.warning("Database unavailable during %s: %s", request.path, type(error).__name__)
            database.mark_unavailable(app, error)
            return _unavailable()
        app.logger.exception("Database error on %s", request.path)
        return _server_error()

    @app.errorhandler(500)
    def server_error(error):
        db.session.rollback()
        app.logger.exception("Unhandled server error: %s", getattr(error, "original_exception", error))
        return _server_error()

    def _server_error():
        if _wants_json():
            return jsonify(ok=False, error="Something went wrong on our side. Please try again."), 500
        try:
            return render_template("errors/500.html"), 500
        except Exception:  # noqa: BLE001 - the error page itself must never fail
            db.session.rollback()
        # Second try without anything that needs the database (user, menus, counts).
        g.db_unavailable = True
        g._login_user = login_manager.anonymous_user()
        try:
            return render_template("errors/500.html"), 500
        except Exception:  # noqa: BLE001
            app.logger.exception("Error page failed to render")
            return "Something went wrong on our side. Please try again.", 500, {"Content-Type": "text/plain"}

    @app.after_request
    def secure_response(response):
        headers = response.headers
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "DENY")
        headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        headers.setdefault("Permissions-Policy", "camera=(self), microphone=(self), geolocation=(), payment=(), usb=()")
        headers.setdefault(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' data: blob:; media-src 'self' https:; "
            "frame-src 'self'; style-src 'self' 'unsafe-inline'; script-src 'self'; "
            "connect-src 'self'; font-src 'self'; frame-ancestors 'none'; "
            "base-uri 'self'; form-action 'self'",
        )
        if app.config["IS_PRODUCTION"]:
            headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        return response

    @app.get("/health")
    def health():
        """Liveness for the host: always 200 and fast, never waits on the database.
        ``database`` is what the app last saw: ok, starting or unavailable."""
        return jsonify(status="ok", database=database.status(app)), 200, {"Cache-Control": "no-store"}

    @app.get("/health/db")
    def health_db():
        """Readiness: 200 only when the database answers. The keep-alive job calls this,
        which also counts as database activity so a free Supabase project is not paused."""
        try:
            database.ping()
        except Exception as error:  # noqa: BLE001
            db.session.rollback()
            database.mark_unavailable(app, error)
            app.logger.warning("Health check: database unreachable (%s).", type(error).__name__)
            return jsonify(status="unavailable", database="unreachable"), 503, {"Cache-Control": "no-store"}
        database.mark_available(app)
        if not database.is_ready(app):
            database.prepare(app, force=True)
        state = database.status(app)
        return jsonify(status="ok" if state == "ok" else "unavailable", database=state), \
            (200 if state == "ok" else 503), {"Cache-Control": "no-store"}


def register_context(app):
    from biblion.ai import engine as ai_engine
    from biblion.messaging import announcements
    from biblion.models import Notification, StudentPreference
    from biblion.navigation import app_navigation, role_label

    @app.context_processor
    def inject_globals():
        values = {
            "app_name": app.config["APP_NAME"],
            "app_tagline": app.config["APP_TAGLINE"],
            "institution": app.config["INSTITUTION"],
            "ai_name": app.config["AI_NAME"],
            "ai_available": ai_engine.is_available(),
            "data_saver": False,
            "unread_notification_count": 0,
            "nav": {"sections": [], "active": None},
            "user_role": "",
        }
        if getattr(g, "db_unavailable", False):
            return values
        try:
            if not current_user.is_authenticated:
                return values
            if current_user.is_student:
                preference = StudentPreference.query.filter_by(student_id=current_user.id).first()
                values["data_saver"] = bool(preference and preference.data_saver)
            unread = Notification.query.filter_by(user_id=current_user.id, is_read=False).count()
            counts = {"unread_notification_count": unread}
            if current_user.is_student and unread:
                counts["unread_announcements"] = announcements.unread_count(current_user)
            values.update(unread_notification_count=unread, nav=app_navigation(current_user, counts),
                          user_role=role_label(current_user))
        except SQLAlchemyError:
            db.session.rollback()
            g.db_unavailable = True
        return values
