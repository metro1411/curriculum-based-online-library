"""Helpers shared by the Head of Department and Curriculum Administrator workspaces.

Both workspaces list large tables (modules, students, audit entries) with the
same filter, pagination and "answer JSON to fetch, redirect otherwise" rules,
so they live here once.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta

from flask import abort, flash, jsonify, redirect, request

from biblion.extensions import db
from biblion.models import AuditLog, User

# SQLite and Postgres integers stop here; larger ids in a URL can never match
# a row and some drivers raise on them, so they are answered with a 404.
MAX_ID = 2**31 - 1


def guard_ids():
    for value in (request.view_args or {}).values():
        if isinstance(value, int) and not 0 < value <= MAX_ID:
            abort(404)


def wants_json() -> bool:
    accept = request.headers.get("Accept", "")
    return accept.startswith("application/json")


def safe_next(fallback: str) -> str:
    target = request.form.get("next") or request.args.get("next") or ""
    if target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return fallback


def respond(message: str, category: str = "success", *, fallback: str, ok: bool = True,
            status: int | None = None, **data):
    """JSON for the governance script, flash and redirect for plain forms."""
    if wants_json():
        return jsonify(ok=ok, message=message, category=category, **data), status or (200 if ok else 409)
    flash(message, category)
    return redirect(safe_next(fallback))


def int_arg(name: str, *, source=None) -> int | None:
    raw = (source if source is not None else request.args).get(name, "")
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if 0 < value <= MAX_ID else None


def text_arg(name: str, limit: int = 100) -> str:
    return " ".join((request.args.get(name) or "").split())[:limit]


def choice_arg(name: str, choices, default: str = "") -> str:
    value = request.args.get(name) or default
    return value if value in choices else default


def paginate(query, per_page: int):
    page = int_arg("page") or 1
    result = query.paginate(page=min(page, 100000), per_page=per_page, error_out=False)
    if result.pages and page > result.pages:
        result = query.paginate(page=result.pages, per_page=per_page, error_out=False)
    return result


def date_arg(name: str) -> date | None:
    try:
        return date.fromisoformat((request.args.get(name) or "").strip())
    except ValueError:
        return None


def unplaced_filter():
    return db.or_(User.programme_id.is_(None), User.nta_level_id.is_(None), User.semester_id.is_(None))


def filter_students(query, *, programme_ids=None):
    """Apply the shared student filters. Returns (query, filters)."""
    filters = {
        "q": text_arg("q"),
        "programme": int_arg("programme"),
        "placement": choice_arg("placement", {"placed", "unplaced"}),
    }
    if filters["q"]:
        like = f"%{filters['q']}%"
        query = query.filter(db.or_(User.full_name.ilike(like), User.registration_number.ilike(like),
                                    User.email.ilike(like)))
    if filters["programme"] and (programme_ids is None or filters["programme"] in programme_ids):
        query = query.filter(User.programme_id == filters["programme"])
    if filters["placement"] == "unplaced":
        query = query.filter(unplaced_filter())
    elif filters["placement"] == "placed":
        query = query.filter(~unplaced_filter())
    return query, filters


def filter_audit(query):
    """Apply the audit log filters (action, actor, dates). Returns (query, filters)."""
    filters = {
        "action": text_arg("action", 80),
        "actor": text_arg("actor"),
        "start": date_arg("from"),
        "end": date_arg("to"),
    }
    if filters["action"]:
        query = query.filter(AuditLog.action == filters["action"])
    if filters["actor"]:
        if filters["actor"].lower() == "system":
            query = query.filter(AuditLog.actor_id.is_(None))
        else:
            like = f"%{filters['actor']}%"
            actor_ids = db.select(User.id).where(db.or_(User.full_name.ilike(like), User.email.ilike(like)))
            query = query.filter(AuditLog.actor_id.in_(actor_ids))
    if filters["start"]:
        query = query.filter(AuditLog.created_at >= datetime.combine(filters["start"], time.min))
    if filters["end"]:
        query = query.filter(AuditLog.created_at < datetime.combine(filters["end"] + timedelta(days=1), time.min))
    return query.order_by(AuditLog.created_at.desc(), AuditLog.id.desc()), filters


def audit_actions(query) -> list[str]:
    return [row[0] for row in query.with_entities(AuditLog.action).distinct().order_by(AuditLog.action).all()]


def page_args(filters: dict) -> dict:
    """Query-string arguments that keep the current filters on pagination links."""
    args = {}
    for key, value in filters.items():
        if value in (None, "", False):
            continue
        key = {"start": "from", "end": "to"}.get(key, key)
        args[key] = value.isoformat() if isinstance(value, date) else value
    return args
