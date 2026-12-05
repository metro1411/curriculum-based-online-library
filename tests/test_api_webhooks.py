"""Outgoing webhooks: signing, delivery after commit, and failures that never break the caller."""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from biblion.extensions import db
from biblion.integrations import webhooks
from biblion.models import AuditLog, Module, WebhookEndpoint


class _Receiver(BaseHTTPRequestHandler):
    received: list = []

    def do_POST(self):  # noqa: N802
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.received.append((dict(self.headers), body))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def receiver():
    _Receiver.received = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/hook", _Receiver.received
    server.shutdown()


@pytest.fixture
def inline(app, monkeypatch):
    monkeypatch.setitem(app.config, "WEBHOOK_DELIVERY", "inline")
    yield
    with app.app_context():
        WebhookEndpoint.query.delete()
        db.session.commit()


def add_endpoint(app, url, *events):
    with app.app_context():
        endpoint = WebhookEndpoint(url=url, events=" ".join(events or webhooks.EVENTS), secret=webhooks.new_secret())
        db.session.add(endpoint)
        db.session.commit()
        return endpoint.id, endpoint.secret


def test_delivery_is_signed_and_verifiable(app, inline, receiver):
    url, received = receiver
    endpoint_id, secret = add_endpoint(app, url, "module.archived")
    with app.test_request_context():
        webhooks.emit("module.archived", {"module": {"id": 1, "code": "DEMO 01", "name": "DEMO"}})
        webhooks.emit("curriculum.published", {"ignored": True})  # not subscribed
    assert len(received) == 1
    headers, body = received[0]
    assert headers["X-Biblion-Event"] == "module.archived"
    assert webhooks.verify(secret, headers["X-Biblion-Timestamp"], body, headers["X-Biblion-Signature"])
    assert not webhooks.verify("whsec_wrong", headers["X-Biblion-Timestamp"], body, headers["X-Biblion-Signature"])
    assert not webhooks.verify(secret, "1", body, headers["X-Biblion-Signature"])  # stale timestamp
    payload = json.loads(body)
    assert payload["event"] == "module.archived" and payload["data"]["module"]["code"] == "DEMO 01"
    assert payload["id"] == headers["X-Biblion-Delivery"]
    with app.app_context():
        endpoint = db.session.get(WebhookEndpoint, endpoint_id)
        assert endpoint.last_status == "204" and endpoint.last_ok and endpoint.failure_count == 0


def test_events_held_until_commit_and_dropped_on_rollback(app, inline, receiver):
    url, received = receiver
    add_endpoint(app, url, "curriculum.undone")
    with app.app_context():
        webhooks.emit_on_commit("curriculum.undone", {"n": 1})
        assert received == []
        db.session.rollback()
        db.session.commit()
        assert received == []
        webhooks.emit_on_commit("curriculum.undone", {"n": 2})
        db.session.commit()
    assert [json.loads(body)["data"]["n"] for _, body in received] == [2]


def test_failed_delivery_never_breaks_the_triggering_request(app, inline, hod, hod_module_id):
    endpoint_id, _ = add_endpoint(app, "http://127.0.0.1:9/unreachable", "module.archived")
    response = hod.post(f"/department/curriculum/modules/{hod_module_id}/archive")
    assert response.status_code in (200, 302)
    with app.app_context():
        assert db.session.get(Module, hod_module_id).publication_status == "archived"
        endpoint = db.session.get(WebhookEndpoint, endpoint_id)
        assert endpoint.last_status == "error" and endpoint.failure_count == 1 and endpoint.last_error


def test_background_delivery_does_not_block(app, monkeypatch, receiver):
    url, received = receiver
    monkeypatch.setitem(app.config, "WEBHOOK_DELIVERY", "thread")
    add_endpoint(app, url, "module.archived")
    started = []
    real_thread = threading.Thread

    def spy(*args, **kwargs):
        thread = real_thread(*args, **kwargs)
        started.append(thread)
        return thread

    monkeypatch.setattr(webhooks.threading, "Thread", spy)
    try:
        with app.test_request_context():
            webhooks.emit("module.archived", {"module": {"id": 2}})
        started[0].join(timeout=10)
        assert len(received) == 1
    finally:
        with app.app_context():
            WebhookEndpoint.query.delete()
            db.session.commit()


def test_url_rules():
    assert webhooks.validate_url("https://example.org/x", production=True) == "https://example.org/x"
    assert webhooks.validate_url("http://localhost:8000/x", production=False)
    for url, production in (("http://example.org/x", False), ("http://localhost/x", True),
                            ("ftp://example.org", False), ("https://user:pw@example.org", False), ("", False)):
        with pytest.raises(ValueError):
            webhooks.validate_url(url, production=production)
    assert not webhooks._host_allowed("https://127.0.0.1/x", production=True)


def test_admin_manages_webhooks(app, admin, receiver, inline):
    url, received = receiver
    created = admin.post("/admin/integrations/webhooks", data={"url": url, "events": ["module.archived", "nope"]})
    assert created.status_code == 200
    text = created.get_data(as_text=True)
    assert "whsec_" in text
    with app.app_context():
        endpoint = WebhookEndpoint.query.filter_by(url=url).one()
        endpoint_id, secret = endpoint.id, endpoint.secret
        assert endpoint.event_list == ["module.archived"]
    assert secret in text and secret not in admin.get("/admin/integrations").get_data(as_text=True)
    assert admin.post(f"/admin/integrations/webhooks/{endpoint_id}/test").status_code == 302
    assert json.loads(received[-1][1])["event"] == "ping"
    assert admin.post("/admin/integrations/webhooks", data={"url": "http://example.org/x",
                                                           "events": ["module.archived"]}).status_code == 302
    assert admin.post(f"/admin/integrations/webhooks/{endpoint_id}/delete").status_code == 302
    with app.app_context():
        assert db.session.get(WebhookEndpoint, endpoint_id) is None
        actions = {row.action for row in AuditLog.query.filter_by(target_type="WebhookEndpoint",
                                                                  target_id=str(endpoint_id))}
    assert actions == {"webhook.created", "webhook.deleted"}
