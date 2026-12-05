"""Every GET route (except logout, which would end the shared sessions) answers malicious or missing ids without a server error, for every role."""

import pytest

PAYLOADS = ["1", "999999999", "0", "'%20OR%201=1--", "<script>alert(1)</script>", "../../etc/passwd"]


def _get_routes(app):
    for rule in app.url_map.iter_rules():
        if "GET" in rule.methods and not rule.rule.startswith("/static") and rule.endpoint != "auth.logout":
            yield rule


@pytest.mark.parametrize("role", ["anonymous", "student", "lecturer", "hod", "admin"])
def test_no_get_route_errors(app, request, role):
    client = app.test_client() if role == "anonymous" else request.getfixturevalue(role)
    for rule in _get_routes(app):
        for payload in PAYLOADS:
            url = rule.rule
            for arg in rule.arguments:
                url = url.replace(f"<int:{arg}>", "999999").replace(f"<{arg}>", payload)
                url = url.replace(f"<string:{arg}>", payload)
            response = client.get(url + "?q=%27%22%3E%3Cscript%3E&page=-5&per_page=99999&next=//evil.example")
            assert response.status_code < 500, f"{role} {url} -> {response.status_code}"
            if response.mimetype == "text/html":
                assert b"<script>alert(1)</script>" not in response.data, url
                assert b"\"><script>" not in response.data, url
