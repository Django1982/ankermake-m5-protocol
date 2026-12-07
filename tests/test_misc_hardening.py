"""Smaller hardening items (SEC-11, SEC-17).

- The "open in editor" action launches a desktop program on the server, so it runs only for a
  local, unproxied request; remote callers get the file's name and contents to edit instead.
- The debug log viewer serves only *.log files and no exception text.
- 500 responses carry a generic message and a reference id, never exception text.
- A CRITICAL log record exits the process only on the main (CLI) thread, never inside a web
  request thread.
- The /ws/ctrl quality value rejects booleans; the session fingerprint uses a domain label and
  a sign-in starts a fresh session.
"""

import logging
import threading

import pytest
from test_security_validation import (
    API_KEY,
    _auth_headers,
    _install_security_state,
    _restore_security_state,
)

import web
from cli.logfmt import ExitOnExceptionHandler
from web import app


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    try:
        yield app.test_client()
    finally:
        _restore_security_state(*state)


def test_file_opener_refused_for_proxied_or_remote_requests(secured, monkeypatch):
    launched = []
    monkeypatch.setattr(web, "_open_file_with_default_app", lambda path: launched.append(path) or True)
    url = "/api/settings/filament-service/advanced/open"
    proxied = secured.post(url, headers={**_auth_headers(), "X-Forwarded-For": "100.64.0.9"})
    remote = secured.post(url, headers=_auth_headers(), environ_base={"REMOTE_ADDR": "192.168.1.20"})
    assert proxied.status_code == 403 and remote.status_code == 403
    assert not launched


def test_debug_log_viewer_serves_only_log_files(tmp_path):
    """Run in a fresh interpreter: the debug routes exist only with ANKERCTL_DEV_MODE at import."""
    import subprocess
    import sys
    from pathlib import Path

    (tmp_path / "ankerctl.log").write_text("hello\n")
    (tmp_path / "notes.txt").write_text("not a log\n")
    root = Path(__file__).resolve().parents[1]
    script = (
        "import web\n"
        f"web._log_dir = {str(tmp_path)!r}\n"
        "web.app.config.update(api_key=None, login=False)\n"
        "c = web.app.test_client()\n"
        "print(c.get('/api/debug/logs/notes.txt').status_code, c.get('/api/debug/logs/ankerctl.log').status_code)\n"
    )
    env = {
        **__import__("os").environ,
        "ANKERCTL_DEV_MODE": "true",
        "PYTHONPATH": str(root),
    }
    out = subprocess.run(
        [sys.executable, "-c", script],
        check=False,
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert out.returncode == 0, out.stderr[-2000:]
    assert out.stdout.split()[-2:] == ["400", "200"]


def test_ws_ctrl_rejects_boolean_quality():
    import inspect

    source = inspect.getsource(web)
    assert 'isinstance(msg["quality"], int) and not isinstance(msg["quality"], bool)' in source


def test_internal_error_hides_exception_text(caplog):
    with app.test_request_context(), caplog.at_level(logging.ERROR):
        body, status = web._internal_error(RuntimeError("/home/pi/secret/path failed"), "Snapshot failed")
    assert status == 500
    assert "/home/pi" not in body["error"] and "ref" in body["error"]
    assert "/home/pi/secret/path failed" in caplog.text  # the detail goes to the log


def test_critical_log_does_not_kill_a_request_thread():
    handler = ExitOnExceptionHandler()
    record = logging.LogRecord("x", logging.CRITICAL, __file__, 1, "boom", (), None)
    outcome = []

    def worker():
        try:
            handler.emit(record)
            outcome.append("survived")
        except SystemExit:
            outcome.append("exited")

    t = threading.Thread(target=worker)
    t.start()
    t.join(5)
    assert outcome == ["survived"]
    with pytest.raises(SystemExit):  # the CLI (main thread) still exits
        handler.emit(record)


def test_fingerprint_uses_a_domain_label():
    with app.test_request_context():
        import hashlib
        import hmac

        plain = hmac.new(
            app.secret_key if isinstance(app.secret_key, bytes) else app.secret_key.encode(),
            API_KEY.encode(),
            hashlib.sha256,
        ).hexdigest()[:32]
        assert web._api_key_fingerprint(API_KEY) != plain


def test_sign_in_starts_a_fresh_session(secured):
    with secured.session_transaction() as sess:
        sess["planted"] = "attacker value"
    secured.get(f"/?apikey={API_KEY}")
    with secured.session_transaction() as sess:
        assert "planted" not in sess and sess.get("authenticated")
