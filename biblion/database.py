"""Database start-up: schema, migrations, first-run data and availability.

The site must stay up when the database does not. ``prepare`` runs once at
start-up; if the database cannot be reached (a paused free Supabase project,
a network blip on Render) the app still boots, serves a maintenance page and
retries on later requests, at most once every ``RETRY_SECONDS``.
"""

from __future__ import annotations

import logging
import threading
import time

from sqlalchemy import inspect, text
from sqlalchemy.exc import DBAPIError, OperationalError

from biblion.extensions import db

logger = logging.getLogger("biblion.database")

RETRY_SECONDS = 20
# After a connection failure while running, requests get the maintenance page
# at once for this long instead of each waiting for the connect timeout.
COOL_DOWN_SECONDS = 10
# Errors that mean "the database is unreachable", not "the code is wrong".
UNAVAILABLE_ERRORS = (OperationalError,)

_lock = threading.Lock()


def is_unavailable_error(error):
    """True for connection-level failures (refused, paused, timed out, pool exhausted)."""
    if isinstance(error, UNAVAILABLE_ERRORS):
        return True
    if isinstance(error, DBAPIError) and error.connection_invalidated:
        return True
    from sqlalchemy.exc import TimeoutError as PoolTimeout
    return isinstance(error, PoolTimeout)


def _state(app):
    return app.extensions.setdefault(
        "biblion_db", {"ready": False, "last_attempt": 0.0, "error": None, "failed_at": None})


def is_ready(app):
    return _state(app)["ready"]


def mark_unavailable(app, error=None):
    """Record a connection failure seen while serving a request."""
    state = _state(app)
    state["failed_at"] = time.monotonic()
    state["error"] = type(error).__name__ if error is not None else state["error"]


def mark_available(app):
    _state(app)["failed_at"] = None


def cooling_down(app):
    """True shortly after a connection failure: skip the database and show maintenance."""
    failed_at = _state(app)["failed_at"]
    return failed_at is not None and time.monotonic() - failed_at < COOL_DOWN_SECONDS


def status(app):
    """Database state from what the app last saw, without touching the database."""
    if not is_ready(app):
        return "starting" if _state(app)["error"] is None else "unavailable"
    return "unavailable" if cooling_down(app) else "ok"


def ping():
    """One light query. Raises when the database is unreachable."""
    db.session.execute(text("SELECT 1"))
    db.session.rollback()


def prepare(app, *, force=False):
    """Create tables, migrate, set up storage and first-run data. Never raises.

    Returns True when the database is ready.
    """
    state = _state(app)
    if state["ready"]:
        return True
    now = time.monotonic()
    if not force and now - state["last_attempt"] < RETRY_SECONDS:
        return False
    if not _lock.acquire(blocking=False):
        return False
    try:
        state["last_attempt"] = now
        with app.app_context():
            try:
                db.create_all()
                apply_schema_migrations(app)
                db.create_all()
            except Exception as error:  # noqa: BLE001 - any failure here must not kill the process
                db.session.rollback()
                state.update(error=type(error).__name__, failed_at=time.monotonic())
                logger.error("Database not reachable at start-up (%s); serving maintenance page and retrying.",
                             type(error).__name__)
                return False
            _first_run_setup(app)
        state.update(ready=True, error=None, failed_at=None)
        logger.info("Database ready.")
        return True
    finally:
        _lock.release()


def _first_run_setup(app):
    """Storage bucket, demo accounts, bundled prospectus, duplicate clean-up. Failures are logged only."""
    from biblion.files.storage import ensure_storage_bucket
    try:
        ensure_storage_bucket()
    except Exception:  # noqa: BLE001
        logger.exception("File storage could not be prepared; uploads fall back to local storage.")
    try:
        from biblion import seed
        seed.run()
        db.session.commit()
    except Exception:  # noqa: BLE001
        db.session.rollback()
        logger.exception("First-run data setup failed; the site continues without it.")
    try:
        from biblion.curriculum.dedupe import merge_duplicates
        merged = merge_duplicates()
        db.session.commit()
        if merged:
            logger.info("Archived %s duplicate module(s); their content moved to the surviving record.", merged)
    except Exception:  # noqa: BLE001
        db.session.rollback()
        logger.exception("Duplicate module clean-up failed.")


def apply_schema_migrations(app):
    """Apply small, idempotent schema migrations without deleting learner data."""
    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())

    # New account/profile fields must be added explicitly because SQLAlchemy's
    # create_all intentionally does not alter tables that already exist.
    if "users" in tables:
        user_columns = {column["name"] for column in inspector.get_columns("users")}
        additions = {
            "registration_number": "VARCHAR(10)",
            "account_status": "VARCHAR(20) NOT NULL DEFAULT 'active'",
            "profile_photo_filename": "VARCHAR(300)",
            "profile_photo_mime_type": "VARCHAR(120)",
            "academic_year_id": "INTEGER",
            "deactivated_at": "TIMESTAMP",
            "deactivated_by_id": "INTEGER",
        }
        with db.engine.begin() as connection:
            for name, definition in additions.items():
                if name not in user_columns:
                    connection.execute(text(f"ALTER TABLE users ADD COLUMN {name} {definition}"))
            connection.execute(text(
                "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_registration_number "
                "ON users (registration_number)"
            ))

    inspector = inspect(db.engine)
    tables = set(inspector.get_table_names())
    if "student_preferences" in tables:
        preference_columns = {column["name"] for column in inspector.get_columns("student_preferences")}
        additions = {
            "learning_goal": "VARCHAR(220)",
            "data_saver": "BOOLEAN NOT NULL DEFAULT FALSE",
            "reminder_frequency": "VARCHAR(20) NOT NULL DEFAULT 'daily'",
            "optional_emails": "BOOLEAN NOT NULL DEFAULT TRUE",
            "goal_reminders": "BOOLEAN NOT NULL DEFAULT TRUE",
        }
        with db.engine.begin() as connection:
            for name, definition in additions.items():
                if name not in preference_columns:
                    connection.execute(text(f"ALTER TABLE student_preferences ADD COLUMN {name} {definition}"))

    additions_by_table = {
        "modules": {
            "academic_year_id": "INTEGER",
            "module_type": "VARCHAR(30) NOT NULL DEFAULT 'core'",
            "cohort_label": "VARCHAR(80)",
            "publication_status": "VARCHAR(20) NOT NULL DEFAULT 'published'",
            "created_by_id": "INTEGER",
            "updated_at": "TIMESTAMP",
            "credits": "NUMERIC(6, 2)",
            "curriculum_version_id": "INTEGER REFERENCES curriculum_versions(id)",
            "provenance": "VARCHAR(30)",
        },
        "nta_levels": {
            "year_label": "VARCHAR(40)",
        },
        "ai_messages": {
            "context_label": "VARCHAR(30)",
        },
        "curriculum_versions": {
            "allocation_report_json": "TEXT",
            "undo_journal_json": "TEXT",
            "undone_by_id": "INTEGER REFERENCES users(id)",
            "undone_at": "TIMESTAMP",
        },
        "lecturer_assignments": {
            "status": "VARCHAR(20) NOT NULL DEFAULT 'approved'",
            "reviewed_by_id": "INTEGER",
            "reviewed_at": "TIMESTAMP",
            "rejection_reason": "VARCHAR(500)",
        },
        "topics": {
            "category": "VARCHAR(30) NOT NULL DEFAULT 'concept'",
            "status": "VARCHAR(30) NOT NULL DEFAULT 'planned'",
            "is_published": "BOOLEAN NOT NULL DEFAULT TRUE",
            "updated_at": "TIMESTAMP",
        },
        "resources": {
            "topic_id": "INTEGER",
            "learning_objectives": "TEXT",
            "lecturer_remarks": "TEXT",
        },
        "learning_events": {
            "qualifies_for_streak": "BOOLEAN NOT NULL DEFAULT FALSE",
        },
        "announcements": {
            "recipient_count": "INTEGER NOT NULL DEFAULT 0",
            "emailed": "BOOLEAN NOT NULL DEFAULT FALSE",
        },
    }
    for table_name, additions in additions_by_table.items():
        inspector = inspect(db.engine)
        if table_name not in inspector.get_table_names():
            continue
        column_names = {column["name"] for column in inspector.get_columns(table_name)}
        with db.engine.begin() as connection:
            for name, definition in additions.items():
                if name not in column_names:
                    connection.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {name} {definition}"))

    inspector = inspect(db.engine)
    if "resources" in inspector.get_table_names():
        column_names = {column["name"] for column in inspector.get_columns("resources")}
        legacy_column = "is_demo_content"
        if legacy_column in column_names:
            # This obsolete field had no learner-facing data and prevented new
            # uploads in old SQLite packages.
            with db.engine.begin() as connection:
                connection.execute(text(f"ALTER TABLE resources DROP COLUMN {legacy_column}"))
            app.logger.info("Removed legacy resources schema column during startup migration.")

    # Record where pre-existing modules came from. Modules without a creator
    # were shipped by the seed script and have not been checked against an
    # official prospectus; modules with a creator were added by an HOD.
    if "modules" in inspector.get_table_names():
        with db.engine.begin() as connection:
            connection.execute(text(
                "UPDATE modules SET provenance = 'legacy_seed' "
                "WHERE provenance IS NULL AND created_by_id IS NULL AND curriculum_version_id IS NULL"
            ))
            connection.execute(text(
                "UPDATE modules SET provenance = 'hod_manual' "
                "WHERE provenance IS NULL AND created_by_id IS NOT NULL AND curriculum_version_id IS NULL"
            ))

    # A release briefly retired the Curriculum Administrator role and turned
    # administrators without a department into switched-off HOD accounts.
    # A HOD always has a department, so those accounts are restored.
    if "users" in inspector.get_table_names():
        with db.engine.begin() as connection:
            connection.execute(text(
                "UPDATE users SET role = 'admin', is_active_account = :on "
                "WHERE role = 'department_head' AND department_id IS NULL"), {"on": True})

    # Historical AI prompts must never remain available as lecturer analytics.
    if "learning_events" in inspector.get_table_names():
        with db.engine.begin() as connection:
            connection.execute(text(
                "UPDATE learning_events SET detail = 'Private AI learning question' "
                "WHERE event_type = 'ai_question'"
            ))
