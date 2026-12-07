"""Login-file uploads are size-checked before the body is parsed (SEC-06).

Werkzeug parses a multipart body up to MAX_CONTENT_LENGTH (512 MB by default) into a spooled
temporary file as soon as the route touches ``request.files``, long before config_import's
8 MB check.  The Content-Length is now checked first.
"""

from test_security_validation import (
    API_KEY,
    _install_security_state,
    _restore_security_state,
)

import web.config
from web import app


def test_oversized_login_upload_rejected_before_parsing(tmp_path, monkeypatch):
    state = _install_security_state(tmp_path)
    parsed = []
    monkeypatch.setattr(web.config, "config_import", lambda *a, **k: parsed.append(1))
    try:
        body = b"x" * (web.config.MAX_LOGIN_FILE_BYTES + 256 * 1024)  # past the framing allowance
        resp = app.test_client().post(
            "/api/ankerctl/config/upload",
            data={"login_file": (__import__("io").BytesIO(body), "login.json")},
            headers={"X-Api-Key": API_KEY},
            content_type="multipart/form-data",
        )
    finally:
        _restore_security_state(*state)
    assert resp.status_code == 413
    assert not parsed


def test_small_login_upload_still_reaches_the_handler(tmp_path, monkeypatch):
    state = _install_security_state(tmp_path)
    parsed = []
    monkeypatch.setattr(web.config, "config_import", lambda *a, **k: parsed.append(1))
    try:
        app.test_client().post(
            "/api/ankerctl/config/upload",
            data={"login_file": (__import__("io").BytesIO(b"{}"), "login.json")},
            headers={"X-Api-Key": API_KEY},
            content_type="multipart/form-data",
        )
    finally:
        _restore_security_state(*state)
    assert parsed == [1]
