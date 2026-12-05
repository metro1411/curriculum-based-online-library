"""Public landing page, privacy notice, service worker and offline page."""

from flask import Blueprint, current_app, render_template, redirect, send_from_directory, url_for
from flask_login import current_user
from sqlalchemy.exc import SQLAlchemyError

from biblion.ai import engine as ai_engine
from biblion.extensions import db
from biblion.models import Module, Resource

main_bp = Blueprint("main", __name__)


def _live_modules():
    return Module.query.filter(Module.is_active.is_(True), Module.publication_status == "published")


def _landing_facts():
    """Live counts and one real module for the preview. Never typed-in numbers.

    Returns empty values when the database is unreachable so the public page
    still renders.
    """
    facts = {"module_count": 0, "file_count": 0, "preview": None, "preview_files": []}
    try:
        live = _live_modules()
        facts["module_count"] = live.count()
        facts["file_count"] = (
            Resource.query.join(Module)
            .filter(Resource.verification_status == "verified",
                    Module.is_active.is_(True), Module.publication_status == "published")
            .count()
        )
        busiest = (
            db.session.query(Resource.module_id, db.func.count(Resource.id).label("files"))
            .join(Module)
            .filter(Resource.verification_status == "verified",
                    Module.is_active.is_(True), Module.publication_status == "published")
            .group_by(Resource.module_id)
            .order_by(db.text("files DESC"), Resource.module_id)
            .first()
        )
        if busiest:
            facts["preview"] = db.session.get(Module, busiest[0])
            facts["preview_files"] = (
                Resource.query.filter_by(module_id=busiest[0], verification_status="verified")
                .order_by(Resource.created_at.desc()).limit(4).all()
            )
        else:
            facts["preview"] = live.filter(Module.code.isnot(None)).order_by(Module.id).first()
    except SQLAlchemyError:
        db.session.rollback()
    return facts


@main_bp.route("/")
def landing():
    if current_user.is_authenticated:
        if current_user.is_admin:
            return redirect(url_for("admin.dashboard"))
        if current_user.is_department_head:
            return redirect(url_for("department.dashboard"))
        return redirect(url_for("student.dashboard") if current_user.is_student
                         else url_for("lecturer.dashboard"))
    return render_template("landing.html", ai_available=ai_engine.is_available(), **_landing_facts())


@main_bp.route("/privacy")
def privacy():
    """Plain-language privacy notice (Tanzania Personal Data Protection Act, 2022)."""
    return render_template("privacy.html", ai_model=current_app.config.get("GEMINI_MODEL"))


@main_bp.route("/sw.js")
def service_worker():
    """Served from the site root so the worker can control every page."""
    response = send_from_directory(current_app.static_folder, "sw.js", mimetype="text/javascript", max_age=0)
    response.headers["Cache-Control"] = "no-cache"
    return response


@main_bp.route("/offline")
def offline():
    """Generic page the service worker shows when the network is unreachable."""
    return render_template("offline.html")
