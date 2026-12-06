"""Camera-only token for Home Assistant and other camera clients (SEC-08).

Home Assistant's MJPEG camera cannot send headers, so its URLs need a credential in the query
string. The full API key there would let anyone who can see the HA integration control the
printer, so those URLs carry a separate camera token instead: valid only for reading the
camera (stream, frame, unsaved snapshot, /video), never for anything else.
"""

import pytest
from test_security_validation import (
    API_KEY,
    _install_security_state,
    _restore_security_state,
)

import cli.redact
import web
from web import app

CAMERA_TOKEN = "camera-token-for-tests-0123456789"


@pytest.fixture
def secured(tmp_path, monkeypatch):
    state = _install_security_state(tmp_path)
    monkeypatch.setitem(app.config, "camera_token", CAMERA_TOKEN)
    web._KEY_FAILURES.clear()
    try:
        yield app.test_client()
    finally:
        web._KEY_FAILURES.clear()
        _restore_security_state(*state)


@pytest.mark.parametrize("path", ["/api/camera/stream", "/api/camera/frame", "/api/snapshot", "/video"])
def test_camera_token_opens_camera_reads(secured, path, monkeypatch):
    monkeypatch.setattr(web, "_printer_video_supported", lambda printer_index=None: False)
    assert secured.get(f"{path}?camera_token={CAMERA_TOKEN}").status_code != 401


@pytest.mark.parametrize(
    "method, path",
    [
        ("get", "/api/printers"),
        ("get", "/api/settings/mqtt"),
        ("post", "/api/printer/gcode"),
        ("get", "/api/snapshot?save=1"),
        ("post", "/api/snapshot"),
    ],
)
def test_camera_token_opens_nothing_else(secured, method, path):
    sep = "&" if "?" in path else "?"
    resp = getattr(secured, method)(f"{path}{sep}camera_token={CAMERA_TOKEN}")
    assert resp.status_code in (401, 403, 405)


def test_wrong_camera_token_is_refused_and_counted(secured):
    env = {"REMOTE_ADDR": "203.0.113.30"}
    assert secured.get("/api/snapshot?camera_token=wrong", environ_base=env).status_code == 401
    for _ in range(web._KEY_FAILURE_LIMIT):
        secured.get("/api/snapshot?camera_token=wrong", environ_base=env)
    assert secured.get(f"/api/snapshot?camera_token={CAMERA_TOKEN}", environ_base=env).status_code == 429


def test_camera_token_does_not_sign_a_browser_in(secured):
    secured.get(f"/api/camera/frame?camera_token={CAMERA_TOKEN}")
    with secured.session_transaction() as sess:
        assert not sess.get("authenticated")


def test_home_assistant_urls_carry_the_camera_token_not_the_key(secured, monkeypatch):
    from web.service.homeassistant import HomeAssistantService

    svc = object.__new__(HomeAssistantService)
    svc._printer_index = 0
    mjpeg, snapshot = svc._ha_web_urls()
    for url in (mjpeg, snapshot):
        assert API_KEY not in url and "apikey=" not in url
        assert f"camera_token={CAMERA_TOKEN}" in url


def test_camera_token_is_redacted_in_logs():
    cli.redact.set_secrets([API_KEY])
    assert CAMERA_TOKEN not in cli.redact.redact(f"GET /api/snapshot?camera_token={CAMERA_TOKEN}&x=1")


def test_camera_token_is_persisted_privately(tmp_path):
    import os
    import stat

    value = web._ensure_private_secret_file(tmp_path / "camera_token.key")
    assert len(value) >= 24
    assert stat.S_IMODE(os.stat(tmp_path / "camera_token.key").st_mode) == 0o600


def _ha_with_root(tmp_path):
    from types import SimpleNamespace

    from web.service.homeassistant import HomeAssistantService

    svc = object.__new__(HomeAssistantService)
    svc._config_manager = SimpleNamespace(config_root=tmp_path)
    svc._printer_sn, svc._printer_index = "SN1", 0
    svc._ha_base_url, svc._ha_token = "http://ha.lan:8123", "ha-token"
    svc._ha_mjpeg_entry_id = None
    return svc


def _fake_rest(calls, existing=True):
    def rest(method, path, body=None, **kw):
        calls.append((method, path))
        if method == "GET":
            return [{"domain": "mjpeg", "title": "AnkerMake SN1", "entry_id": "old"}] if existing else []
        if method == "DELETE":
            return {"require_restart": False}
        if path.endswith("/flow"):
            return {"flow_id": "f1"}
        return {"type": "create_entry", "entry_id": "new"}

    return rest


def test_old_camera_entry_is_replaced_once(tmp_path, monkeypatch):
    svc = _ha_with_root(tmp_path)
    calls = []
    monkeypatch.setattr(svc, "_ha_rest_request", _fake_rest(calls))
    monkeypatch.setattr(
        svc,
        "_ha_web_urls",
        lambda: ("http://x/stream?camera_token=t", "http://x/snap?camera_token=t"),
    )
    svc._register_ha_mjpeg_camera()
    assert (
        "DELETE",
        "/api/config/config_entries/entry/old",
    ) in calls and svc._ha_mjpeg_entry_id == "new"
    calls.clear()
    svc._register_ha_mjpeg_camera()  # later reconnect: keep the current entry
    assert not any(m == "DELETE" for m, _ in calls) and svc._ha_mjpeg_entry_id == "old"


def test_unregister_uses_the_entry_endpoint(tmp_path, monkeypatch):
    svc = _ha_with_root(tmp_path)
    calls = []
    monkeypatch.setattr(svc, "_ha_rest_request", _fake_rest(calls))
    svc._ha_mjpeg_entry_id = "abc"
    svc._unregister_ha_mjpeg_camera()
    assert ("DELETE", "/api/config/config_entries/entry/abc") in calls
