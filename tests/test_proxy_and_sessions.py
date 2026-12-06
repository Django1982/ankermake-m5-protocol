"""Reverse-proxy support, Secure cookies and API-key probing (SEC-09, FEAT-03, SEC-10).

- ``ANKERCTL_TRUST_PROXY`` enables ProxyFix (one hop: Caddy on the same host), so the client
  address and scheme come from X-Forwarded-*; the session cookie is then Secure by default.
- Cookie flags parse booleans case-insensitively (Flask's from_prefixed_env ignored "True").
- A key in an /api/ URL authorizes that request only; it never mints a browser session.
- Repeated wrong keys from one client are throttled (429), even if a later key is right.
"""

import flask
import pytest
from test_security_validation import (
    API_KEY,
    _install_security_state,
    _restore_security_state,
)

import web
from web import app


@pytest.mark.parametrize(
    "env, secure, proxied",
    [
        ({}, False, False),
        ({"ANKERCTL_TRUST_PROXY": "true"}, True, True),
        (
            {"ANKERCTL_TRUST_PROXY": "1", "FLASK_SESSION_COOKIE_SECURE": "false"},
            False,
            True,
        ),
        ({"FLASK_SESSION_COOKIE_SECURE": "True"}, True, False),
        ({"SESSION_COOKIE_SECURE": "YES"}, True, False),
        ({"FLASK_SESSION_COOKIE_SECURE": "garbage"}, False, False),
    ],
)
def test_proxy_and_cookie_configuration(env, secure, proxied):
    fresh = flask.Flask("t")
    web._configure_proxy_and_cookies(fresh, env)
    assert fresh.config["SESSION_COOKIE_SECURE"] is secure
    assert (type(fresh.wsgi_app).__name__ == "ProxyFix") is proxied


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    web._KEY_FAILURES.clear()
    try:
        yield app.test_client()
    finally:
        web._KEY_FAILURES.clear()
        _restore_security_state(*state)


def test_api_url_key_does_not_mint_a_session(secured):
    assert secured.get(f"/api/printers?apikey={API_KEY}").status_code != 401
    assert secured.get("/api/printers").status_code == 401  # no cookie was issued
    with secured.session_transaction() as sess:
        assert not sess.get("authenticated")


def test_page_url_key_still_signs_the_browser_in(secured):
    resp = secured.get(f"/?apikey={API_KEY}")
    assert resp.status_code == 302
    assert secured.get("/api/printers").status_code != 401


def test_wrong_keys_are_throttled_per_client(secured):
    env = {"REMOTE_ADDR": "203.0.113.7"}
    for _ in range(web._KEY_FAILURE_LIMIT):
        assert secured.get("/api/printers", headers={"X-Api-Key": "wrong"}, environ_base=env).status_code == 401
    assert secured.get("/api/printers", headers={"X-Api-Key": "wrong"}, environ_base=env).status_code == 429
    # Even the right key is refused during the lockout, so the answer cannot confirm a guess.
    assert secured.get("/api/printers", headers={"X-Api-Key": API_KEY}, environ_base=env).status_code == 429
    # Another client is unaffected.
    other = {"REMOTE_ADDR": "203.0.113.8"}
    assert secured.get("/api/printers", headers={"X-Api-Key": API_KEY}, environ_base=other).status_code != 429


def test_signed_in_browser_is_never_locked_out(secured):
    env = {"REMOTE_ADDR": "203.0.113.20"}
    secured.get(f"/?apikey={API_KEY}", environ_base=env)  # browser sign-in
    for _ in range(web._KEY_FAILURE_LIMIT + 2):
        secured.get("/api/printers", headers={"X-Api-Key": "wrong"}, environ_base=env)
    assert secured.get("/api/printers", environ_base=env).status_code != 429
    assert secured.get("/api/printers", headers={"X-Api-Key": "stale"}, environ_base=env).status_code != 429


def test_untrusted_proxy_does_not_lock_out_every_client(secured, monkeypatch):
    monkeypatch.setitem(app.config, "TRUST_PROXY", False)
    env = {"REMOTE_ADDR": "127.0.0.1"}
    xff = {"X-Forwarded-For": "198.51.100.4"}
    for _ in range(web._KEY_FAILURE_LIMIT + 2):
        secured.get("/api/printers", headers={**xff, "X-Api-Key": "wrong"}, environ_base=env)
    ok = secured.get(
        "/api/printers",
        headers={"X-Forwarded-For": "198.51.100.5", "X-Api-Key": API_KEY},
        environ_base=env,
    )
    assert ok.status_code != 429


def test_lockout_says_when_to_retry(secured):
    env = {"REMOTE_ADDR": "203.0.113.21"}
    for _ in range(web._KEY_FAILURE_LIMIT):
        secured.get("/api/printers", headers={"X-Api-Key": "wrong"}, environ_base=env)
    resp = secured.get("/api/printers", headers={"X-Api-Key": "wrong"}, environ_base=env)
    assert resp.status_code == 429 and resp.headers["Retry-After"] == str(int(web._KEY_FAILURE_WINDOW))


def test_setup_import_with_header_key_mints_no_session(secured, monkeypatch, tmp_path):
    """Setup endpoints sign a browser in after an import, never a client that sent the key."""
    import io

    monkeypatch.setattr(web.config, "config_import", lambda *a, **k: None)
    data = {"login_file": (io.BytesIO(b"{}"), "login.json")}
    resp = secured.post(
        "/api/ankerctl/config/upload",
        data=data,
        headers={"X-Api-Key": API_KEY},
        content_type="multipart/form-data",
    )
    assert resp.status_code < 500
    with secured.session_transaction() as sess:
        assert not sess.get("authenticated")
