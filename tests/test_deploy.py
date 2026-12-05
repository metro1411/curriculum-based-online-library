"""Deployment files stay consistent with each other and with the code."""

from __future__ import annotations

import ast
import re
import runpy
import sys

from conftest import PROJECT_ROOT


def _read(name):
    return (PROJECT_ROOT / name).read_text(encoding="utf-8")


def test_render_blueprint_matches_live_service():
    blueprint = _read("render.yaml")
    assert "name: curriculum-based-online-library" in blueprint
    assert "healthCheckPath: /health\n" in blueprint
    assert "wsgi:app" in blueprint
    for key in ("SECRET_KEY", "DATABASE_URL", "SUPABASE_URL", "SUPABASE_SERVICE_ROLE_KEY",
                "INITIAL_STUDENT_PASSWORD", "INITIAL_LECTURER_PASSWORD", "HOD_ACTIVATION_CODE",
                "ADMIN_ACTIVATION_CODE", "INSTITUTION_NAME", "INSTITUTION_SHORT_NAME"):
        assert f"key: {key}\n" in blueprint, key


def test_python_version_is_consistent():
    pinned = _read(".python-version").strip()
    assert re.search(rf"key: PYTHON_VERSION\n\s+value: {re.escape(pinned)}\n", _read("render.yaml"))
    assert pinned.startswith(f"{sys.version_info.major}.{sys.version_info.minor}")


def test_gunicorn_settings_fit_the_free_plan(monkeypatch):
    monkeypatch.setenv("PORT", "8123")
    settings = runpy.run_path(str(PROJECT_ROOT / "gunicorn.conf.py"))
    assert settings["bind"] == "0.0.0.0:8123"
    assert settings["workers"] == 1 and settings["threads"] >= 2
    assert settings["timeout"] >= 120 and settings["graceful_timeout"] > 0
    assert settings["preload_app"] is False
    assert settings["accesslog"] == "-" and settings["errorlog"] == "-"


def test_wsgi_exposes_the_app():
    import wsgi
    assert wsgi.app.name == "biblion"


def test_keep_alive_pings_the_database_check():
    workflow = _read(".github/workflows/keep-alive.yml")
    assert "*/10 * * * *" in workflow and "workflow_dispatch" in workflow
    assert "https://curriculum-based-online-library.onrender.com" in workflow
    assert '/health/db"' in workflow and "--retry" in workflow and "--fail" in workflow
    assert "python-version-file: .python-version" in _read(".github/workflows/tests.yml")


def _third_party_imports():
    names = set()
    for path in list((PROJECT_ROOT / "biblion").rglob("*.py")) + [PROJECT_ROOT / "app.py", PROJECT_ROOT / "wsgi.py"]:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                names.add(node.module.split(".")[0])
    return {name for name in names if name not in sys.stdlib_module_names and name not in {"biblion", "app"}}


def test_every_import_is_pinned_and_every_pin_is_used():
    distributions = {
        "flask": "Flask", "flask_sqlalchemy": "Flask-SQLAlchemy", "sqlalchemy": "SQLAlchemy",
        "flask_login": "Flask-Login", "flask_wtf": "Flask-WTF", "werkzeug": "Werkzeug",
        "dotenv": "python-dotenv", "psycopg": "psycopg[binary]", "google": "google-genai",
        "markdown": "Markdown", "bleach": "bleach", "pypdf": "pypdf", "docx": "python-docx",
        "pptx": "python-pptx", "markupsafe": "Flask", "click": "Flask", "jinja2": "Flask",
    }
    pins = {line.split("==")[0] for line in _read("requirements.txt").splitlines()
            if line and not line.startswith("#")}
    imported = _third_party_imports()
    assert imported <= set(distributions), imported - set(distributions)
    needed = {distributions[name] for name in imported} | {"gunicorn"}
    # psycopg is loaded by SQLAlchemy from DATABASE_URL rather than imported.
    needed.add("psycopg[binary]")
    assert pins == needed, pins ^ needed
    assert all("==" in line for line in _read("requirements.txt").splitlines() if line and not line.startswith("#"))
