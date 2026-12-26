"""Ops console auth: signed cookie sessions, login/logout, route protection, chat tokens."""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.auth import (
    OPS_COOKIE_NAME,
    chat_token,
    check_ops_credentials,
    make_session_token,
    verify_chat_token,
    verify_session_token,
)
from tests.part2_helpers import NOW0, TEST_SECRET, at, make_settings
from tests.part3_helpers import (
    OPS_COOKIE,
    OPS_PASSWORD,
    OPS_TTL_HOURS,
    OPS_USER,
    login,
    make_env,
)

T0 = NOW0


@pytest.fixture
def env():
    e = make_env()
    yield e
    e.close()


def _settings(**overrides):
    params = {
        "ops_username": OPS_USER,
        "ops_password": OPS_PASSWORD,
        "ops_session_ttl_hours": OPS_TTL_HOURS,
    }
    params.update(overrides)
    return make_settings(**params)


# ------------------------------------------------------------------- tokens
def test_chat_token_is_deterministic_id_bound_and_secret_bound():
    s = _settings()
    tok = chat_token(7, s)
    assert tok == chat_token(7, s)
    assert len(tok) >= 24
    assert tok != chat_token(8, s)
    assert verify_chat_token(7, tok, s) is True
    assert verify_chat_token(8, tok, s) is False
    assert verify_chat_token(7, tok[:-1] + ("A" if tok[-1] != "A" else "B"), s) is False
    assert verify_chat_token(7, "", s) is False
    assert verify_chat_token(7, None, s) is False

    other = _settings(session_secret="another-secret")
    assert chat_token(7, other) != tok
    assert verify_chat_token(7, tok, other) is False


def test_session_token_roundtrip_expiry_and_tampering():
    s = _settings()
    token = make_session_token(OPS_USER, s, now=T0)
    assert token.count(".") == 1
    assert verify_session_token(token, s, now=T0) == OPS_USER
    assert verify_session_token(token, s, now=T0 + timedelta(hours=OPS_TTL_HOURS - 0.01)) == OPS_USER
    assert verify_session_token(token, s, now=T0 + timedelta(hours=OPS_TTL_HOURS)) is None
    assert verify_session_token(token, s, now=T0 + timedelta(days=2)) is None

    raw, sig = token.split(".")
    assert verify_session_token(f"{raw}.{'A' * len(sig)}", s, now=T0) is None
    assert verify_session_token(f"{raw}x.{sig}", s, now=T0) is None
    assert verify_session_token(token, _settings(session_secret="wrong"), now=T0) is None
    assert verify_session_token("", s, now=T0) is None
    assert verify_session_token(None, s, now=T0) is None
    for garbage in ("abc", "a.b", "a.b.c", ".", "..", "not-base64.sig"):
        assert verify_session_token(garbage, s, now=T0) is None

    other_user = make_session_token("someone-else", s, now=T0)
    assert verify_session_token(other_user, s, now=T0) is None

    # A token signed under a different TTL/secret combination is not accepted.
    assert verify_session_token(token, _settings(session_secret=TEST_SECRET + "x"), now=T0) is None


def test_check_ops_credentials_compares_exactly():
    s = _settings(ops_password="p@ss word+1")
    assert check_ops_credentials(OPS_USER, "p@ss word+1", s) is True
    assert check_ops_credentials(OPS_USER, "p@ss word 1", s) is False
    assert check_ops_credentials(OPS_USER + " ", "p@ss word+1", s) is False
    assert check_ops_credentials("admin", "p@ss word+1", s) is False
    assert check_ops_credentials(OPS_USER, "", s) is False
    assert check_ops_credentials("", OPS_PASSWORD, s) is False


# --------------------------------------------------------------- login flow
def test_login_page_and_successful_login_cookie_flags(env):
    app, client = env.build()
    page = client.get("/ops/login")
    assert page.status_code == 200
    assert 'action="/ops/login"' in page.text
    assert "<!--LOGIN_ERROR-->" not in page.text
    assert "Invalid username or password." not in page.text
    assert "/static/style.css" in page.text

    err_page = client.get("/ops/login?error=1")
    assert err_page.status_code == 200
    assert "Invalid username or password." in err_page.text
    assert "<!--LOGIN_ERROR-->" not in err_page.text

    resp = login(client)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/ops"
    cookie = resp.headers.get("set-cookie", "").lower()
    assert "httponly" in cookie
    assert "samesite=lax" in cookie
    assert "secure" not in cookie
    assert f"max-age={OPS_TTL_HOURS * 3600}" in cookie
    assert client.cookies.get(OPS_COOKIE_NAME)

    me = client.get("/api/ops/me")
    assert me.status_code == 200
    assert me.json() == {"username": OPS_USER}
    assert me.headers["cache-control"] == "no-store"

    home = client.get("/ops")
    assert home.status_code == 200
    assert "/static/ops.js" in home.text
    assert 'id="metrics-cards"' in home.text

    # Already signed in: the login page redirects to the console.
    again = client.get("/ops/login", follow_redirects=False)
    assert again.status_code == 303
    assert again.headers["location"] == "/ops"


def test_login_in_production_marks_cookie_secure(env):
    app, client = env.build(app_env="production")
    resp = login(client)
    assert resp.status_code == 303
    assert "secure" in resp.headers.get("set-cookie", "").lower()


def test_bad_credentials_do_not_set_cookie(env):
    app, client = env.build()
    for username, password in [
        (OPS_USER, "wrong-password"),
        ("admin", OPS_PASSWORD),
        ("", ""),
        (OPS_USER + "x", OPS_PASSWORD),
    ]:
        resp = login(client, username=username, password=password)
        assert resp.status_code == 303
        assert resp.headers["location"] == "/ops/login?error=1"
        assert OPS_COOKIE_NAME not in resp.headers.get("set-cookie", "")
    assert client.get("/api/ops/me").status_code == 401


def test_oversized_login_body_is_rejected(env):
    app, client = env.build()
    resp = client.post(
        "/ops/login",
        content=b"username=" + b"a" * 9000,
        headers={"content-type": "application/x-www-form-urlencoded"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/ops/login?error=1"
    assert client.get("/api/ops/me").status_code == 401


def test_logout_clears_cookie_and_protects_again(env):
    app, client = env.build()
    login(client)
    assert client.get("/api/ops/me").status_code == 200
    resp = client.post("/ops/logout", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/ops/login"
    assert client.get("/api/ops/me").status_code == 401
    assert client.get("/ops", follow_redirects=False).status_code == 303


# ----------------------------------------------------------- route guarding
def test_ops_pages_and_api_require_valid_session(env):
    app, client = env.build()
    for method, path, body in [
        ("GET", "/ops", None),
        ("GET", "/api/ops/me", None),
        ("GET", "/api/ops/conversations", None),
        ("GET", "/api/ops/conversations/1", None),
        ("GET", "/api/ops/timeline", None),
        ("GET", "/api/ops/metrics", None),
        ("POST", "/api/ops/conversations", {"awb": "DLV2607100001"}),
        ("POST", "/api/ops/conversations/1/takeover", {}),
        ("POST", "/api/ops/conversations/1/reply", {"text": "hello"}),
    ]:
        resp = client.request(method, path, json=body, follow_redirects=False)
        if path == "/ops":
            assert resp.status_code == 303, path
            assert resp.headers["location"] == "/ops/login"
        else:
            assert resp.status_code == 401, path
            assert resp.headers["cache-control"] == "no-store"

    # Forged cookie value
    client.cookies.set(OPS_COOKIE, "forged.cookie")
    assert client.get("/api/ops/me").status_code == 401
    assert client.get("/ops", follow_redirects=False).status_code == 303


def test_expired_or_foreign_cookie_is_rejected(env):
    app, client = env.build()
    expired = make_session_token(OPS_USER, app.state.settings, now=at(hours=-OPS_TTL_HOURS - 1))
    client.cookies.set(OPS_COOKIE, expired)
    assert client.get("/api/ops/me").status_code == 401
    assert client.get("/ops", follow_redirects=False).status_code == 303

    foreign = make_session_token(OPS_USER, _settings(session_secret="other-secret"), now=NOW0)
    client.cookies.set(OPS_COOKIE, foreign)
    assert client.get("/api/ops/me").status_code == 401


def test_session_ttl_comes_from_settings(env):
    app, client = env.build(ops_session_ttl_hours=1)
    s = app.state.settings
    token = make_session_token(OPS_USER, s, now=NOW0)
    assert token.count(".") == 1
    assert verify_session_token(token, s, now=at(minutes=59)) == OPS_USER
    assert verify_session_token(token, s, now=at(hours=1)) is None
