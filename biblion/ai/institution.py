"""The institution Biblion AI serves, read from ``Config.INSTITUTION``.

Nothing institution-specific is written in code: the sample institution's
name, regulator and level naming all come from configuration.
"""

from __future__ import annotations

from flask import current_app, has_app_context

_FALLBACK = {
    "name": "your institution",
    "short_name": "the institution",
    "country": "",
    "regulator": "the national regulator",
    "level_name": "Level",
}


def institution():
    values = dict(_FALLBACK)
    if has_app_context():
        configured = current_app.config.get("INSTITUTION") or {}
        values.update({key: value for key, value in configured.items() if value})
    return values


def ai_name():
    if has_app_context():
        return current_app.config.get("AI_NAME") or "Biblion AI"
    return "Biblion AI"


def level_range():
    """e.g. "4–8", from the live curriculum's levels; "" when unknown."""
    if not has_app_context():
        return ""
    cache = current_app.extensions.setdefault("biblion_ai_cache", {})
    if "level_range" in cache:
        return cache["level_range"]
    value = ""
    try:
        from sqlalchemy import func
        from biblion.extensions import db
        from biblion.models import NtaLevel
        low, high = db.session.query(func.min(NtaLevel.level_number), func.max(NtaLevel.level_number)).one()
        if low is not None and high is not None:
            value = f"{low}–{high}" if low != high else str(low)
    except Exception:  # noqa: BLE001 - optional detail only
        return ""
    cache["level_range"] = value
    return value
