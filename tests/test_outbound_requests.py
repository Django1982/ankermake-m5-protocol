"""Outbound request validation (SEC-03).

- Untrusted URLs (printer preview images from MQTT, Apprise URL attachments) may reach only
  public addresses over http(s); every redirect hop is re-checked and downloads are capped.
- Operator-configured URLs (external camera, Home Assistant, Apprise server) keep LAN and
  localhost targets, but only allowed schemes, never link-local/metadata, multicast or
  unspecified addresses, and Home Assistant requests never follow redirects (the bearer token
  would follow them).
- ffmpeg reads external cameras with a protocol whitelist that excludes ``file``.
- Apprise local-file attachments are limited to the temporary directory.
"""

import os
import socket
import tempfile
import urllib.request

import pytest

import web.camera
from web.lib import outbound


def _resolve_to(monkeypatch, ip):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda host, port, *a, **k: [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port or 0),
            )
        ],
    )


# --- untrusted URLs -------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",
        "10.0.0.5",
        "192.168.1.2",
        "172.16.0.1",
        "169.254.169.254",
        "100.64.1.2",
        "0.0.0.0",
        "224.0.0.1",
        "::1",
        "fe80::1",
        "fc00::1",
    ],
)
def test_untrusted_urls_reject_non_public_targets(monkeypatch, ip):
    _resolve_to(monkeypatch, ip)
    with pytest.raises(outbound.BlockedURL):
        outbound.check_untrusted_url("https://cdn.example.com/p.png")


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://example.com/x",
        "gopher://x",
        "http://",
        "https:///p",
    ],
)
def test_untrusted_urls_reject_schemes_and_hostless(monkeypatch, url):
    _resolve_to(monkeypatch, "93.184.216.34")
    with pytest.raises(outbound.BlockedURL):
        outbound.check_untrusted_url(url)


def test_untrusted_urls_accept_public(monkeypatch):
    _resolve_to(monkeypatch, "93.184.216.34")
    assert outbound.check_untrusted_url("https://cdn.example.com/p.png") == "https://cdn.example.com/p.png"


def test_untrusted_redirect_to_internal_is_blocked(monkeypatch):
    calls = []

    def fake_getaddrinfo(host, port, *a, **k):
        calls.append(host)
        ip = "127.0.0.1" if host == "internal.example" else "93.184.216.34"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    handler = outbound.ValidatingRedirectHandler(outbound.check_untrusted_url)
    req = urllib.request.Request("https://cdn.example.com/p.png")
    with pytest.raises(outbound.BlockedURL):
        handler.redirect_request(req, None, 302, "Found", {}, "http://internal.example/admin")


# --- operator-configured URLs ---------------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "rtsp://192.168.1.50/live",
        "http://10.0.0.2:8080/mjpg",
        "http://camera.lan/x",
        "http://127.0.0.1:8123",
        "https://ha.example.com",
        "http://[::1]:8123",
        "http://[::ffff:127.0.0.1]:8123",
    ],
)
def test_configured_urls_allow_lan_and_localhost(url):
    assert outbound.check_configured_url(url, schemes={"http", "https", "rtsp", "rtmp"}) == url


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "ftp://x/y",
        "http://169.254.169.254/latest",
        "http://[fe80::1]/",
        "http://224.0.0.1/",
        "http://0.0.0.0/",
        "http://[::2]/",
        "http://240.0.0.1/",
    ],
)
def test_configured_urls_reject_dangerous(url):
    with pytest.raises(outbound.BlockedURL):
        outbound.check_configured_url(url, schemes={"http", "https", "rtsp", "rtmp"})


def test_camera_settings_reject_metadata_address():
    with pytest.raises(ValueError):
        web.camera._validate_camera_url("http://169.254.169.254/latest/meta-data", "stream_url")


def test_home_assistant_requests_do_not_follow_redirects():
    from web.service.homeassistant import HomeAssistantService

    opener = HomeAssistantService._ha_opener()
    assert any(isinstance(h, outbound.NoRedirectHandler) for h in opener.handlers)


def test_home_assistant_rejects_file_url():
    from web.service.homeassistant import HomeAssistantService

    svc = object.__new__(HomeAssistantService)
    assert svc._ha_rest_request("GET", "/api/", ha_base_url="file:///etc", ha_token="t") is None


# --- ffmpeg and Apprise ------------------------------------------------------------------------


def test_external_camera_ffmpeg_uses_a_protocol_whitelist_without_file(monkeypatch):
    seen = {}

    class P:
        def __init__(self, cmd, **kw):
            seen["cmd"] = cmd

    monkeypatch.setattr(web.camera.subprocess, "Popen", P)
    web.camera.open_external_mjpeg_stream("ffmpeg", "rtsp://192.168.1.50/live")
    cmd = seen["cmd"]
    i = cmd.index("-protocol_whitelist")
    assert "file" not in cmd[i + 1].split(",") and cmd.index("-protocol_whitelist") < cmd.index("-i")


def test_apprise_local_attachments_limited_to_tempdir(tmp_path):
    from libflagship.notifications.apprise_client import _allowed_local_attachment

    with tempfile.NamedTemporaryFile(delete=False, suffix=".jpg") as inside:
        pass
    try:
        assert _allowed_local_attachment(inside.name)
        assert not _allowed_local_attachment("/etc/passwd")
        assert not _allowed_local_attachment(os.path.expanduser("~/.config/ankerctl/default.json"))
    finally:
        os.remove(inside.name)


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:4470/api/debug/state",
        "http://169.254.169.254/latest",
        "file:///etc/passwd",
    ],
)
def test_thumbnail_proxy_refuses_internal_preview_urls(monkeypatch, url):
    import web
    from web import app

    def no_network(*a, **k):
        raise AssertionError("no request may be made for a refused URL")

    monkeypatch.setattr("urllib.request.build_opener", no_network)
    with app.test_request_context():
        result = web._proxy_preview_image_response(url)
    assert isinstance(result, tuple) and result[1] == 400
