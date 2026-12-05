"""Sign-in throttling, open-redirect and activation-code checks."""

from biblion.routes import auth


def test_backslash_next_is_not_followed():
    assert auth._safe_next("/\\evil.example") is None
    assert auth._safe_next("//evil.example") is None
    assert auth._safe_next("https://evil.example") is None
    assert auth._safe_next("/dashboard") == "/dashboard"


def test_repeated_failed_sign_ins_are_locked(client):
    auth._FAILED_LOGINS.clear()
    for _ in range(auth._MAX_FAILURES):
        assert client.post("/login", data={"identifier": "nobody@example.test", "password": "x"}).status_code == 200
    locked = client.post("/login", data={"identifier": "nobody@example.test", "password": "x"})
    assert locked.status_code == 429 and b"Too many failed sign-in attempts" in locked.data
    auth._FAILED_LOGINS.clear()


def test_security_headers_present(client):
    headers = client.get("/").headers
    assert "frame-ancestors 'none'" in headers["Content-Security-Policy"]
    assert headers["X-Content-Type-Options"] == "nosniff"
