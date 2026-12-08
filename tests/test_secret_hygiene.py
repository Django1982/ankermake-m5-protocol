"""The API key must not leak into logs, API responses or process arguments (SEC-08, OPS-04).

A key is planted, then every path that used to carry it is exercised: Werkzeug-style access
log lines and headers in log records, the camera integration URLs returned by
``GET /api/settings/camera``, and the argv of the internal ffmpeg processes that read
``/video`` (readable by any local user in ``/proc/<pid>/cmdline``).  Internal ffmpeg
processes authenticate with a separate random token that only ``/video`` accepts.
"""

import logging

import pytest
from test_security_validation import (
    API_KEY,
    _auth_headers,
    _install_security_state,
    _restore_security_state,
)

import cli.redact
import web
import web.camera
from web import app


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    cli.redact.set_secrets([API_KEY])
    try:
        yield app.test_client()
    finally:
        _restore_security_state(*state)


# --- logs -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "logger, fmt, args",
    [
        (
            "werkzeug",
            '%s - - [x] "%s" 200 -',
            ("127.0.0.1", f"GET /?apikey={API_KEY}&printer_index=0 HTTP/1.1"),
        ),
        (
            "werkzeug",
            '%s - - [x] "%s" 200 -',
            ("127.0.0.1", f"GET /video?for_timelapse=1&apikey={API_KEY} HTTP/1.1"),
        ),
        ("web", "request headers: %s", (f"X-Api-Key: {API_KEY}",)),
        ("web", "config dump %s", (f"api_key={API_KEY}",)),
        ("web", f"plain {API_KEY} in a message", ()),
    ],
)
def test_log_records_never_contain_the_key(secured, caplog, logger, fmt, args):
    cli.redact.install()
    with caplog.at_level(logging.DEBUG):
        logging.getLogger(logger).warning(fmt, *args)
    text = "\n".join(r.getMessage() for r in caplog.records)
    assert API_KEY not in text
    assert "REDACTED" in text


def test_console_log_endpoint_never_returns_the_key(secured):
    cli.redact.install()
    web._get_console_log_buffer()  # attaches the buffer handler to the root logger
    logging.getLogger("werkzeug").warning('"GET /?apikey=%s HTTP/1.1" 302 -', API_KEY)
    body = secured.get("/api/console/logs", headers=_auth_headers()).get_data(as_text=True)
    assert API_KEY not in body
    assert "REDACTED" in body


def test_console_log_endpoint_redacts_tracebacks(secured):
    """The console formatter must reuse the redacted exc_text, not format exc_info again."""
    cli.redact.install()
    web._get_console_log_buffer()
    try:
        raise RuntimeError(f"upstream said: key={API_KEY}")
    except RuntimeError:
        logging.getLogger("web.test").exception("request failed")
    body = secured.get("/api/console/logs", headers=_auth_headers()).get_data(as_text=True)
    assert "request failed" in body
    assert API_KEY not in body


def test_redact_handles_urls_headers_and_literals():
    cli.redact.set_secrets(["s3cr3t-value-123"])
    assert cli.redact.redact("GET /x?a=1&apikey=abcdef&b=2") == "GET /x?a=1&apikey=REDACTED&b=2"
    assert cli.redact.redact("x-api-key: abcdef") == "x-api-key: REDACTED"
    assert cli.redact.redact("token s3cr3t-value-123 end") == "token REDACTED end"
    assert cli.redact.redact("nothing to hide") == "nothing to hide"


# --- API responses ----------------------------------------------------------------------------


def test_camera_settings_never_return_the_key(secured):
    resp = secured.get("/api/settings/camera", headers=_auth_headers())
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert API_KEY not in body
    assert "YOUR_API_KEY" in body


# --- internal ffmpeg ------------------------------------------------------------------------


def test_internal_token_is_not_the_api_key_and_only_opens_video(secured, monkeypatch):
    monkeypatch.setattr(web, "_printer_video_supported", lambda printer_index=None: False)
    header = web._internal_video_header()
    name, _, token = header.partition(": ")
    token = token.strip()
    assert API_KEY not in header and len(token) >= 32
    assert secured.get("/video", headers={name: token}).status_code != 401
    assert secured.get("/video", headers={name: "wrong"}).status_code == 401
    assert secured.get("/api/printers", headers={name: token}).status_code == 401


def test_printer_video_url_never_carries_a_key():
    url = web.camera.build_printer_video_url("127.0.0.1", 4470, for_timelapse=True, printer_index=0)
    assert "apikey" not in url


def test_snapshot_ffmpeg_argv_has_no_api_key(secured, monkeypatch):
    seen = []

    def fake_run(ffmpeg_path, input_url, output_path, **kw):
        seen.append((input_url, kw.get("input_args")))
        with open(output_path, "wb") as fh:
            fh.write(b"\xff\xd8jpeg")

    monkeypatch.setattr(web.camera, "_run_ffmpeg_snapshot", fake_run)
    monkeypatch.setattr(web, "_ffmpeg_path", lambda: "ffmpeg")
    path = web._capture_selected_camera_snapshot_temp(
        {"source": "printer", "effective_source": "printer", "printer_index": 0},
        require_active_stream=False,
    )
    assert seen, "ffmpeg was not invoked"
    assert API_KEY not in repr(seen)
    assert any(web._internal_video_header() in (args or []) for _url, args in seen)
    import os

    os.remove(path)
