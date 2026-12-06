"""Cross-site request protections (SEC-02).

Sibling hosts on the same tailnet (``*.<tailnet>.ts.net``) are *same-site*, so the browser
sends ankerctl's session cookie with their form posts and WebSocket handshakes.  Browser
requests that change state, and every WebSocket handshake, must now come from ankerctl's own
origin; WebSockets are authenticated before the upgrade.  Clients that send ``X-Api-Key``
(slicers, scripts) are not browsers submitting forms and are unaffected.
"""

import pytest
from test_security_validation import (
    API_KEY,
    _install_security_state,
    _restore_security_state,
)

from web import app

TARGET = "/api/settings/timelapse"  # 400 for this payload once past the checks


@pytest.fixture
def client(tmp_path):
    state = _install_security_state(tmp_path)
    try:
        c = app.test_client()
        c.get(f"/?apikey={API_KEY}")  # browser sign-in: session cookie
        yield c
    finally:
        _restore_security_state(*state)


def _post(c, **headers):
    return c.post(TARGET, json=[], headers=headers).status_code


def test_cookie_post_from_a_sibling_origin_is_refused(client):
    assert _post(client, Origin="https://other-host.example-tailnet.ts.net") == 403


def test_cookie_post_from_own_origin_passes(client):
    assert _post(client, Origin="http://localhost") == 400


@pytest.mark.parametrize(
    "site, status",
    [("same-site", 403), ("cross-site", 403), ("same-origin", 400), ("none", 400)],
)
def test_sec_fetch_site_without_origin(client, site, status):
    assert _post(client, **{"Sec-Fetch-Site": site}) == status


def test_null_origin_is_refused(client):
    assert _post(client, Origin="null") == 403


def test_api_key_clients_are_not_origin_checked(client):
    assert _post(client, Origin="https://slicer.invalid", **{"X-Api-Key": API_KEY}) == 400


def test_cross_origin_post_refused_even_without_an_api_key(tmp_path):
    state = _install_security_state(tmp_path)
    app.config["api_key"] = None
    try:
        status = app.test_client().post(TARGET, json=[], headers={"Origin": "https://evil.example"}).status_code
    finally:
        _restore_security_state(*state)
    assert status == 403


@pytest.mark.parametrize("path", ["/ws/mqtt", "/ws/video", "/ws/ctrl", "/ws/upload", "/ws/pppp-state"])
def test_websocket_from_foreign_origin_is_refused_before_upgrade(client, path):
    assert client.get(path, headers={"Origin": "https://other-host.example-tailnet.ts.net"}).status_code == 403


@pytest.mark.parametrize("path", ["/ws/mqtt", "/ws/ctrl"])
def test_websocket_requires_auth_before_upgrade(tmp_path, path):
    state = _install_security_state(tmp_path)
    try:
        status = app.test_client().get(path, headers={"Origin": "http://localhost"}).status_code
    finally:
        _restore_security_state(*state)
    assert status == 401


def test_authenticated_same_origin_websocket_reaches_the_handler(client):
    status = client.get("/ws/mqtt", headers={"Origin": "http://localhost"}).status_code
    assert status not in (401, 403)
