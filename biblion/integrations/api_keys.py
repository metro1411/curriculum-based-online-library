"""API keys for other systems calling /api/v1.

A key looks like ``bib_<43 random characters>``. Only its SHA-256 hex digest
and the first 12 characters (for recognition) are stored; the full secret is
shown to the administrator once, at creation.
"""

from __future__ import annotations

import hashlib
import secrets
import threading
import time
from datetime import timedelta

from biblion.extensions import db
from biblion.models import ApiKey, utcnow, utcnow_naive

KEY_PREFIX = "bib_"
VISIBLE_PREFIX_LENGTH = 12

SCOPES = {
    "curriculum:read": "Departments, programmes, levels, modules and curriculum versions",
    "resources:read": "Metadata of verified resources in published modules",
    "users:read": "User directory: id, role, name, department and programme placement",
    "users:identity": "Adds email and registration number to the user directory (needs users:read)",
}

EXPIRY_CHOICES = {"30": 30, "90": 90, "365": 365, "never": None}

# Write last_used_at at most this often per key, so reads do not turn into writes.
_TOUCH_INTERVAL = timedelta(minutes=1)


def hash_key(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()


def create_key(*, name, scopes, expires_in_days=None, user=None):
    """Stage a new key. Returns ``(ApiKey, secret)``; the secret is never stored."""
    clean = {scope for scope in scopes if scope in SCOPES}
    if "users:identity" in clean:
        clean.add("users:read")
    clean = sorted(clean)
    if not clean:
        raise ValueError("Choose at least one scope.")
    name = (name or "").strip()[:100]
    if not name:
        raise ValueError("Give the key a name.")
    secret = KEY_PREFIX + secrets.token_urlsafe(32)
    row = ApiKey(
        name=name, prefix=secret[:VISIBLE_PREFIX_LENGTH], key_hash=hash_key(secret),
        scopes=" ".join(clean), created_by_id=getattr(user, "id", None),
        expires_at=(utcnow() + timedelta(days=expires_in_days)) if expires_in_days else None,
    )
    db.session.add(row)
    return row, secret


def authenticate(secret: str):
    """The usable key for this secret, or None (unknown, revoked or expired)."""
    if not secret or not secret.startswith(KEY_PREFIX) or len(secret) > 200:
        return None
    key = ApiKey.query.filter_by(key_hash=hash_key(secret)).first()
    if key is None or not secrets.compare_digest(key.key_hash, hash_key(secret)) or not key.is_usable:
        return None
    now = utcnow_naive()
    last = key.last_used_at.replace(tzinfo=None) if key.last_used_at else None
    if last is None or now - last >= _TOUCH_INTERVAL:
        key.last_used_at = utcnow()
        db.session.commit()
    return key


def has_scope(key, scope) -> bool:
    return scope in key.scope_list


class RateLimiter:
    """Fixed one-minute window per key, kept in process memory.

    Each server process counts separately, so with N worker processes a key
    can make up to N x limit requests a minute. That is enough to stop a
    runaway client; it is not a billing-grade quota.
    """

    def __init__(self):
        self._windows: dict[int, tuple[int, int]] = {}
        self._lock = threading.Lock()

    def hit(self, key_id: int, limit: int):
        """Count one request. Returns ``(allowed, remaining, seconds_until_reset)``."""
        now = time.time()
        window = int(now // 60)
        with self._lock:
            start, count = self._windows.get(key_id, (window, 0))
            if start != window:
                start, count = window, 0
            count += 1
            self._windows[key_id] = (start, count)
            if len(self._windows) > 10000:  # drop stale windows
                self._windows = {k: v for k, v in self._windows.items() if v[0] == window}
        reset = int((window + 1) * 60 - now) + 1
        return count <= limit, max(limit - count, 0), reset

    def reset(self):
        with self._lock:
            self._windows.clear()


rate_limiter = RateLimiter()
