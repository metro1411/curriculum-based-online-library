"""Outgoing webhooks: signed, best-effort event notifications to other systems.

Delivery never blocks or breaks the request that caused the event:

* ``emit(event, data)`` is called *after* ``db.session.commit()``; it hands the
  event to a background thread and returns at once.
* ``emit_on_commit(event, data)`` is for code that does not commit itself
  (e.g. the prospectus service): the event is held on the session and sent
  only if the transaction commits; a rollback drops it.

Each delivery is a JSON ``POST`` signed with HMAC-SHA256 over
``"<timestamp>.<raw body>"`` using the endpoint's secret:

    X-Biblion-Event:      curriculum.published
    X-Biblion-Delivery:   <uuid>
    X-Biblion-Timestamp:  <unix seconds>
    X-Biblion-Signature:  sha256=<hex digest>

There are no retries: receivers should reconcile with the read API
(``updated_since``) if they miss an event. Failures are logged and recorded
on the endpoint (``last_status``, ``last_error``, ``failure_count``).
"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import secrets
import socket
import threading
import time
import uuid
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from flask import current_app, has_app_context
from sqlalchemy import event as sa_event
from sqlalchemy.orm import Session

from biblion.extensions import db
from biblion.models import WebhookEndpoint, utcnow

logger = logging.getLogger(__name__)

EVENTS = {
    "curriculum.published": "A prospectus went live",
    "curriculum.undone": "The live prospectus was undone",
    "resource.published": "A verified resource became available to students",
    "module.archived": "A Head of Department archived a module",
}
TIMEOUT_SECONDS = 5
_PENDING_KEY = "biblion_webhooks_pending"
_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


# ---------------------------------------------------------------------------
# Registration helpers
# ---------------------------------------------------------------------------

def new_secret() -> str:
    return "whsec_" + secrets.token_urlsafe(32)


def validate_url(url: str, *, production: bool) -> str:
    """Return the cleaned URL or raise ValueError. https only; http for localhost outside production."""
    url = (url or "").strip()
    if len(url) > 500:
        raise ValueError("The URL is too long.")
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if not host or parts.username or parts.password:
        raise ValueError("Enter a full URL such as https://example.org/biblion-events.")
    if parts.scheme == "https":
        return url
    if parts.scheme == "http" and host in _LOCAL_HOSTS and not production:
        return url
    raise ValueError("Webhook URLs must use https (http is allowed only for localhost in development).")


def clean_events(values) -> list[str]:
    return sorted({value for value in values if value in EVENTS})


# ---------------------------------------------------------------------------
# Signing
# ---------------------------------------------------------------------------

def sign(secret: str, timestamp: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256)
    return "sha256=" + digest.hexdigest()


def verify(secret: str, timestamp: str, body: bytes, signature: str, *, tolerance=300) -> bool:
    """Reference receiver check (also used by the tests)."""
    try:
        if abs(time.time() - int(timestamp)) > tolerance:
            return False
    except (TypeError, ValueError):
        return False
    return hmac.compare_digest(sign(secret, timestamp, body), signature or "")


# ---------------------------------------------------------------------------
# Emitting
# ---------------------------------------------------------------------------

def build_envelope(event: str, data: dict) -> dict:
    institution = current_app.config.get("INSTITUTION", {}) if has_app_context() else {}
    return {
        "id": str(uuid.uuid4()),
        "event": event,
        "created_at": utcnow().isoformat(),
        "institution": institution.get("short_name"),
        "data": data,
    }


def emit(event: str, data: dict) -> None:
    """Send an event after the triggering transaction has committed. Never raises."""
    try:
        if event not in EVENTS or not has_app_context():
            return
        _dispatch(current_app._get_current_object(), [build_envelope(event, data)])
    except Exception:  # noqa: BLE001 - webhooks must never break the caller
        logger.exception("Could not queue webhook event %s", event)


def emit_on_commit(event: str, data: dict) -> None:
    """Hold an event until the current transaction commits. Never raises."""
    try:
        if event not in EVENTS or not has_app_context():
            return
        session = db.session()
        if not session.in_transaction():
            session.begin()  # so a rollback before the next commit drops the event
        pending = session.info.setdefault(_PENDING_KEY, [])
        pending.append((current_app._get_current_object(), build_envelope(event, data)))
    except Exception:  # noqa: BLE001
        logger.exception("Could not queue webhook event %s", event)


@sa_event.listens_for(Session, "after_commit")
def _after_commit(session):
    pending = session.info.pop(_PENDING_KEY, None)
    if not pending:
        return
    try:
        by_app = {}
        for app, envelope in pending:
            by_app.setdefault(app, []).append(envelope)
        for app, envelopes in by_app.items():
            _dispatch(app, envelopes)
    except Exception:  # noqa: BLE001
        logger.exception("Could not dispatch webhook events")


@sa_event.listens_for(Session, "after_soft_rollback")
def _after_rollback(session, previous_transaction):
    if previous_transaction.parent is None:
        session.info.pop(_PENDING_KEY, None)


def _dispatch(app, envelopes):
    if app.config.get("WEBHOOK_DELIVERY", "thread") == "inline":
        _deliver_all(app, envelopes)
        return
    threading.Thread(target=_deliver_all, args=(app, envelopes), name="biblion-webhooks", daemon=True).start()


def _deliver_all(app, envelopes):
    """Runs in its own app context (and so its own database session)."""
    try:
        with app.app_context():
            names = {envelope["event"] for envelope in envelopes}
            endpoints = [endpoint for endpoint in WebhookEndpoint.query.filter_by(is_active=True).all()
                         if names & set(endpoint.event_list)]
            for endpoint in endpoints:
                for envelope in envelopes:
                    if envelope["event"] in endpoint.event_list:
                        deliver(endpoint, envelope, production=app.config.get("IS_PRODUCTION", False))
            if endpoints:
                db.session.commit()
    except Exception:  # noqa: BLE001
        logger.exception("Webhook delivery run failed")


# ---------------------------------------------------------------------------
# Delivery
# ---------------------------------------------------------------------------

class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None  # a redirect is reported as the 3xx status, never followed


_opener = build_opener(_NoRedirect)


def _host_allowed(url: str, production: bool) -> bool:
    """In production refuse hosts that resolve to private, loopback or link-local addresses."""
    if not production:
        return True
    parts = urlsplit(url)
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or 443, proto=socket.IPPROTO_TCP)
    except OSError:
        return False
    return bool(infos) and all(ipaddress.ip_address(info[4][0]).is_global for info in infos)


def deliver(endpoint, envelope, *, production=False):
    """POST one event to one endpoint and record the outcome on it. Returns the status text."""
    body = json.dumps(envelope, separators=(",", ":"), sort_keys=True).encode("utf-8")
    timestamp = str(int(time.time()))
    status, error = None, None
    try:
        validate_url(endpoint.url, production=production)
        if not _host_allowed(endpoint.url, production):
            status, error = "refused", "The host resolves to a private or unknown address."
        else:
            request = Request(endpoint.url, data=body, method="POST", headers={
                "Content-Type": "application/json",
                "User-Agent": "Biblion-Webhooks/1",
                "X-Biblion-Event": envelope["event"],
                "X-Biblion-Delivery": envelope["id"],
                "X-Biblion-Timestamp": timestamp,
                "X-Biblion-Signature": sign(endpoint.secret, timestamp, body),
            })
            with _opener.open(request, timeout=TIMEOUT_SECONDS) as response:
                status = str(response.status)
    except HTTPError as exc:
        status, error = str(exc.code), f"HTTP {exc.code}"
    except ValueError as exc:
        status, error = "refused", str(exc)
    except (URLError, OSError) as exc:
        status, error = "error", str(getattr(exc, "reason", exc))[:300]
    except Exception as exc:  # noqa: BLE001
        status, error = "error", type(exc).__name__
    ok = status is not None and status.isdigit() and 200 <= int(status) < 300
    endpoint.last_delivery_at = utcnow()
    endpoint.last_status = status
    endpoint.last_error = None if ok else (error or f"HTTP {status}")[:300]
    endpoint.failure_count = 0 if ok else (endpoint.failure_count or 0) + 1
    if not ok:
        logger.warning("Webhook %s to endpoint %s failed: %s", envelope["event"], endpoint.id, endpoint.last_error)
    return status


# ---------------------------------------------------------------------------
# Payloads for the events (called from the workflows; each is one line there)
# ---------------------------------------------------------------------------

def _version_data(version):
    return {"curriculum_version": {
        "id": version.id, "label": version.label, "academic_year": version.academic_year_label,
        "status": version.status, "is_demo": version.is_demo,
    }}


def curriculum_published(version):
    if getattr(version, "status", None) == "published":
        emit_on_commit("curriculum.published", _version_data(version))


def curriculum_undone(version):
    emit_on_commit("curriculum.undone", _version_data(version))


def resource_published(resource, *, was_verified=False):
    """Call after commit when a resource is saved; sends only when it has just become verified."""
    try:
        if not resource.is_verified or was_verified:
            return
        module = resource.module
        emit("resource.published", {"resource": {
            "id": resource.id, "title": resource.title, "resource_type": resource.resource_type,
            "module_id": module.id, "module_code": module.code,
        }})
    except Exception:  # noqa: BLE001
        logger.exception("Could not build resource.published event")


def module_archived(module):
    try:
        emit("module.archived", {"module": {"id": module.id, "code": module.code, "name": module.name}})
    except Exception:  # noqa: BLE001
        logger.exception("Could not build module.archived event")
