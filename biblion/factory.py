"""Application factory."""

from __future__ import annotations

import logging
import os

from flask import Flask, flash, redirect, request, url_for
from werkzeug.middleware.proxy_fix import ProxyFix

from biblion import cli, database, performance, web
from biblion.config import Config, ensure_directories
from biblion.extensions import csrf, db, login_manager
from biblion.utils import human_filesize

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")

_REQUIRED_IN_PRODUCTION = (
    "SECRET_KEY", "DATABASE_URL", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY",
    "INITIAL_STUDENT_PASSWORD", "INITIAL_LECTURER_PASSWORD", "HOD_ACTIVATION_CODE",
)


def _check_production_config(config):
    """Refuse to start a production deploy with missing secrets (the host keeps the previous one live)."""
    missing = [key for key in _REQUIRED_IN_PRODUCTION if not os.environ.get(key, "").strip()]
    if missing:
        raise RuntimeError("Missing production configuration: " + ", ".join(missing))
    for key in ("INITIAL_STUDENT_PASSWORD", "INITIAL_LECTURER_PASSWORD"):
        if len(config[key]) < 12:
            raise RuntimeError(f"{key} must be at least 12 characters in production.")
    if len(config["HOD_ACTIVATION_CODE"]) < 16:
        raise RuntimeError("HOD_ACTIVATION_CODE must be at least 16 characters in production.")


def create_app(config_overrides=None):
    ensure_directories()
    app = Flask("biblion")
    app.config.from_object(Config)
    if config_overrides:
        app.config.update(config_overrides)
    if app.config["IS_PRODUCTION"]:
        _check_production_config(app.config)
    if app.config["TRUST_PROXY_HEADERS"]:
        app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1, x_prefix=1)

    db.init_app(app)
    login_manager.init_app(app)
    csrf.init_app(app)
    app.jinja_env.filters["filesize"] = human_filesize
    app.jinja_env.trim_blocks = True
    app.jinja_env.lstrip_blocks = True

    _register_login_manager()
    web.register(app)
    _register_blueprints(app)
    web.register_context(app)
    performance.init_app(app)
    cli.register(app)

    database.prepare(app, force=True)
    return app


def _register_login_manager():
    from biblion.models import User

    login_manager.login_message = ""

    @login_manager.user_loader
    def load_user(user_id):
        return db.session.get(User, int(user_id))

    @login_manager.unauthorized_handler
    def unauthorized():
        flash("Please log in to continue.", "warning")
        return redirect(url_for("auth.login", next=request.path))


def _register_blueprints(app):
    from biblion.routes.admin import admin_bp
    from biblion.routes.ai import ai_bp
    from biblion.routes.api import api_bp
    from biblion.routes.auth import auth_bp
    from biblion.routes.department import department_bp
    from biblion.routes.integrations import integrations_bp
    from biblion.routes.lecturer import lecturer_bp
    from biblion.routes.main import main_bp
    from biblion.routes.notifications import notifications_bp
    from biblion.routes.profile import profile_bp
    from biblion.routes.student import student_bp

    for blueprint in (main_bp, auth_bp, profile_bp, student_bp, lecturer_bp, department_bp,
                      notifications_bp, ai_bp, api_bp, admin_bp, integrations_bp):
        app.register_blueprint(blueprint)
