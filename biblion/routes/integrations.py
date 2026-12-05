"""Curriculum Administrator: API keys and webhooks for other systems (/admin/integrations)."""

from __future__ import annotations

from flask import Blueprint, abort, current_app, flash, redirect, render_template, request, url_for
from flask_login import current_user, login_required

from biblion.audit import record_audit
from biblion.extensions import db
from biblion.integrations import api_keys, webhooks
from biblion.models import ApiKey, WebhookEndpoint, utcnow

integrations_bp = Blueprint("integrations", __name__, url_prefix="/admin/integrations")


@integrations_bp.before_request
@login_required
def require_admin():
    if not current_user.is_admin:
        abort(403)


def _page(status=200, **extra):
    response = current_app.make_response((render_template(
        "admin/integrations.html",
        keys=ApiKey.query.order_by(ApiKey.revoked_at.isnot(None), ApiKey.created_at.desc()).all(),
        endpoints=WebhookEndpoint.query.order_by(WebhookEndpoint.created_at.desc()).all(),
        scopes=api_keys.SCOPES, events=webhooks.EVENTS, expiry_choices=api_keys.EXPIRY_CHOICES,
        api_base=request.url_root.rstrip("/") + "/api/v1",
        **extra,
    ), status))
    # Pages that show a secret must never be cached.
    response.headers["Cache-Control"] = "no-store"
    return response


@integrations_bp.route("")
def index():
    return _page()


@integrations_bp.route("/keys", methods=["POST"])
def create_key():
    expiry = request.form.get("expires", "90")
    if expiry not in api_keys.EXPIRY_CHOICES:
        expiry = "90"
    try:
        key, secret = api_keys.create_key(
            name=request.form.get("name", ""), scopes=request.form.getlist("scopes"),
            expires_in_days=api_keys.EXPIRY_CHOICES[expiry], user=current_user,
        )
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("integrations.index"))
    db.session.flush()
    record_audit("api_key.created", "ApiKey", target_id=key.id, target_label=key.name,
                 details={"scopes": key.scope_list, "prefix": key.prefix, "expires_days": expiry})
    db.session.commit()
    return _page(new_secret={"label": f"API key “{key.name}”", "value": secret})


@integrations_bp.route("/keys/<int:key_id>/revoke", methods=["POST"])
def revoke_key(key_id):
    key = db.get_or_404(ApiKey, key_id)
    if key.revoked_at is None:
        key.revoked_at = utcnow()
        key.revoked_by_id = current_user.id
        record_audit("api_key.revoked", "ApiKey", target_id=key.id, target_label=key.name,
                     details={"prefix": key.prefix})
        db.session.commit()
        flash(f"API key “{key.name}” revoked.", "success")
    return redirect(url_for("integrations.index"))


@integrations_bp.route("/webhooks", methods=["POST"])
def create_webhook():
    events = webhooks.clean_events(request.form.getlist("events"))
    try:
        url = webhooks.validate_url(request.form.get("url", ""), production=current_app.config["IS_PRODUCTION"])
    except ValueError as error:
        flash(str(error), "error")
        return redirect(url_for("integrations.index"))
    if not events:
        flash("Choose at least one event.", "error")
        return redirect(url_for("integrations.index"))
    endpoint = WebhookEndpoint(url=url, events=" ".join(events), secret=webhooks.new_secret(),
                               created_by_id=current_user.id)
    db.session.add(endpoint)
    db.session.flush()
    record_audit("webhook.created", "WebhookEndpoint", target_id=endpoint.id, target_label=url[:240],
                 details={"events": events})
    db.session.commit()
    return _page(new_secret={"label": f"Signing secret for {url}", "value": endpoint.secret})


@integrations_bp.route("/webhooks/<int:endpoint_id>/delete", methods=["POST"])
def delete_webhook(endpoint_id):
    endpoint = db.get_or_404(WebhookEndpoint, endpoint_id)
    record_audit("webhook.deleted", "WebhookEndpoint", target_id=endpoint.id, target_label=endpoint.url[:240])
    db.session.delete(endpoint)
    db.session.commit()
    flash("Webhook removed.", "success")
    return redirect(url_for("integrations.index"))


@integrations_bp.route("/webhooks/<int:endpoint_id>/test", methods=["POST"])
def test_webhook(endpoint_id):
    endpoint = db.get_or_404(WebhookEndpoint, endpoint_id)
    envelope = webhooks.build_envelope("ping", {"message": "Test delivery from Biblion."})
    status = webhooks.deliver(endpoint, envelope, production=current_app.config["IS_PRODUCTION"])
    db.session.commit()
    if endpoint.last_ok:
        flash(f"Test delivered (HTTP {status}).", "success")
    else:
        flash(f"Test failed: {endpoint.last_error}", "error")
    return redirect(url_for("integrations.index"))
