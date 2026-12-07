"""Regression tests for the first review of the private v1.12.0 fixes.

Each test fails on the code as first written and covers a bypass or gap the review found:
Apprise sending refused attachments to the server anyway, WebSocket key guessing escaping the
lockout, the preview sandbox CSP being overwritten, UNC host names with cmd.exe
metacharacters, non-canonical IPv4 literals, external-camera snapshots skipping URL checks,
HA MQTT TLS environment variables, and Origin scheme checks.
"""

from types import SimpleNamespace

import pytest
from test_security_validation import (
    API_KEY,
    _install_security_state,
    _restore_security_state,
)

import web
from libflagship import outbound
from libflagship.notifications import apprise_client
from libflagship.notifications.apprise_client import AppriseClient
from web import app


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    web._KEY_FAILURES.clear()
    try:
        yield app.test_client()
    finally:
        web._KEY_FAILURES.clear()
        _restore_security_state(*state)


def test_refused_attachments_are_not_forwarded_as_json(monkeypatch):
    sent = []
    monkeypatch.setattr(
        apprise_client.requests,
        "post",
        lambda url, **kw: sent.append(kw) or SimpleNamespace(status_code=200, ok=True, text="{}", json=dict),
    )
    client = AppriseClient(
        {
            "enabled": True,
            "server_url": "http://apprise.lan",
            "key": "k",
            "events": {"print_finished": True},
        }
    )
    client.send(
        "print_finished",
        title="t",
        body="b",
        attachments=["http://169.254.169.254/latest/meta-data/", "/etc/passwd"],
    )
    for call in sent:
        assert "attach" not in (call.get("json") or {})
        assert not call.get("files")


def test_apprise_posts_do_not_follow_redirects(monkeypatch):
    calls = []
    monkeypatch.setattr(
        apprise_client.requests,
        "post",
        lambda url, **kw: calls.append(kw) or SimpleNamespace(status_code=200, ok=True, text="{}", json=dict),
    )
    AppriseClient(
        {
            "enabled": True,
            "server_url": "http://apprise.lan",
            "key": "k",
            "events": {"print_finished": True},
        }
    ).send("print_finished", title="t", body="b")
    assert calls and all(c.get("allow_redirects") is False for c in calls)


def test_websocket_key_guessing_is_throttled(secured):
    env = {"REMOTE_ADDR": "203.0.113.9"}
    for _ in range(web._KEY_FAILURE_LIMIT):
        secured.get("/ws/mqtt?apikey=wrong", environ_base=env)
    assert secured.get("/ws/mqtt?apikey=wrong", environ_base=env).status_code == 429
    assert secured.get(f"/ws/mqtt?apikey={API_KEY}", environ_base=env).status_code == 429


def test_preview_sandbox_csp_survives_after_request():
    with app.test_request_context():
        resp = app.make_response(("img", 200, {"Content-Security-Policy": "default-src 'none'; sandbox"}))
        resp = web.add_security_headers(resp)
    assert resp.headers["Content-Security-Policy"] == "default-src 'none'; sandbox"


@pytest.mark.parametrize(
    "path",
    [
        r"\\a&calc\share",
        r"\\%OS%\share",
        r"\\a) & calc & (\share",
        r"\\a!x!\share",
        r"\\a^b\share",
    ],
)
def test_unc_host_rejects_cmd_metacharacters(path):
    with pytest.raises(ValueError):
        web._build_windows_launcher_bat(path)


def test_unc_and_drive_paths_still_work():
    assert web._build_windows_launcher_bat(r"\\nas\share\ankerctl")
    assert web._build_windows_launcher_bat(r"C:\ankerctl")


@pytest.mark.parametrize(
    "url",
    [
        "http://0xa9fea9fe/",
        "http://2852039166/",
        "http://0251.0376.0251.0376/",
        "http://169.254.43518/",
        "http://[::ffff:169.254.169.254]/",
    ],
)
def test_configured_url_rejects_alternate_ipv4_literals(url):
    with pytest.raises(outbound.BlockedURL):
        outbound.check_configured_url(url, schemes={"http"})


def test_configured_url_keeps_lan_hosts():
    assert outbound.check_configured_url("http://192.168.1.50:8080/stream", schemes={"http"})
    assert outbound.check_configured_url("http://camera.lan/stream", schemes={"http"})


def test_untrusted_url_bad_port_is_blocked():
    with pytest.raises(outbound.BlockedURL):
        outbound.check_untrusted_url("http://example.com:99999/")


def test_external_snapshot_validates_the_url(tmp_path, monkeypatch):
    from web import camera

    ran = []
    monkeypatch.setattr(camera, "_run_ffmpeg_snapshot", lambda *a, **k: ran.append(a))
    settings = {
        "source": camera.CAMERA_SOURCE_EXTERNAL,
        "external": {
            "snapshot_url": "http://169.254.169.254/latest/",
            "stream_url": "",
        },
    }
    with pytest.raises((camera.CameraCaptureError, ValueError)):
        camera.capture_camera_snapshot_to_file(settings, "ffmpeg", str(tmp_path / "x.jpg"), host="127.0.0.1", port=4470)
    assert not ran


def test_ha_mqtt_tls_env_overrides_config(monkeypatch):
    from web.service.homeassistant import HomeAssistantService

    monkeypatch.setenv("HA_MQTT_TLS", "true")
    monkeypatch.setenv("HA_MQTT_CA_CERT", "/etc/ssl/ha.pem")
    assert HomeAssistantService._tls_settings({"mqtt_tls": False, "mqtt_ca_cert": ""}) == (True, "/etc/ssl/ha.pem")
    monkeypatch.delenv("HA_MQTT_TLS")
    monkeypatch.delenv("HA_MQTT_CA_CERT")
    assert HomeAssistantService._tls_settings({"mqtt_tls": "false"}) == (False, None)


@pytest.mark.parametrize(
    "origin, secure, ok",
    [
        ("https://ankerctl.example", True, True),
        ("http://ankerctl.example", True, False),
        ("evil://ankerctl.example", False, False),
        ("http://ankerctl.example", False, True),
    ],
)
def test_origin_scheme_must_match(origin, secure, ok):
    base = "https://ankerctl.example/" if secure else "http://ankerctl.example/"
    with app.test_request_context("/api/x", base_url=base, method="POST", headers={"Origin": origin}):
        assert web._request_from_own_origin() is ok


def test_internal_video_header_ends_with_crlf():
    with app.test_request_context():
        assert web._internal_video_header().endswith("\r\n")


def test_tracebacks_are_redacted(caplog):
    import logging

    import cli.redact

    cli.redact.install()
    cli.redact.set_secrets(["tb-secret-value-42"])
    try:
        raise RuntimeError("failed with tb-secret-value-42 in it")
    except RuntimeError:
        with caplog.at_level(logging.ERROR):
            logging.getLogger("t").exception("boom")
    text = logging.Formatter().format(caplog.records[-1])
    assert "tb-secret-value-42" not in text and "REDACTED" in text
