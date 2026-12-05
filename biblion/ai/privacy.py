"""Strip personal identifiers from text before it leaves the server for Gemini.

Removes the signed-in user's own name, registration number and email, plus
anything shaped like an email address or a registration/phone number
(8 to 10 digit runs). Curriculum content (lecturer material, prospectus) is
not personal and is not touched.
"""

from __future__ import annotations

import re

NAME_TOKEN = "[name]"
EMAIL_TOKEN = "[email]"
NUMBER_TOKEN = "[number]"

_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Registration numbers are 8-10 digits; phone numbers look the same (up to
# 12 with a country code). Single spaces between digit groups are allowed.
_ID_NUMBER = re.compile(r"(?<!\d)(?<!\d[.,/\-])\+?\d(?: ?\d){7,11}(?!\d|[.,/\-]\d)")


def _name_parts(full_name):
    parts = [p for p in re.split(r"[\s,.\-]+", full_name or "") if len(p) >= 3]
    return sorted(set(parts), key=len, reverse=True)


def redact(text, user=None):
    """Return ``text`` without the user's identifiers or email/ID-shaped strings."""
    if not text:
        return text or ""
    value = str(text)
    email = (getattr(user, "email", None) or "").strip()
    if email:
        value = re.sub(re.escape(email), EMAIL_TOKEN, value, flags=re.I)
    value = _EMAIL.sub(EMAIL_TOKEN, value)
    registration = (getattr(user, "registration_number", None) or "").strip()
    if registration:
        spaced = r"[ \-]?".join(re.escape(ch) for ch in registration)
        value = re.sub(spaced, NUMBER_TOKEN, value, flags=re.I)

    def number(match):
        digits = re.sub(r"\D", "", match.group(0))
        return NUMBER_TOKEN if 8 <= len(digits) <= 12 else match.group(0)

    value = _ID_NUMBER.sub(number, value)
    full_name = (getattr(user, "full_name", None) or "").strip()
    if full_name:
        value = re.sub(re.escape(full_name), NAME_TOKEN, value, flags=re.I)
        for part in _name_parts(full_name):
            value = re.sub(rf"\b{re.escape(part)}\b", NAME_TOKEN, value, flags=re.I)
        value = re.sub(rf"{re.escape(NAME_TOKEN)}(?:\s+{re.escape(NAME_TOKEN)})+", NAME_TOKEN, value)
    return value
