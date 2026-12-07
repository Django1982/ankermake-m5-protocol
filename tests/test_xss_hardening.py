"""Cross-site scripting hardening for the web UI (SEC-01).

- Filament profiles: numeric fields must be numbers, ``color`` a hex colour, and no ``<``/``>``
  survives sanitizing (the bounded tag regex left tags over 1000 characters intact).
- ``escapeHtml()`` in ``static/ankersrv.js`` escapes quotes too (attribute breakout), no inline
  event handler is built, and the filament diameter is escaped.
- The thumbnail proxy serves only real images (by magic bytes, never the remote's
  Content-Type), capped in size, with ``nosniff`` and a sandboxing CSP.
- The page CSP no longer allows inline scripts.
"""

import io
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from test_security_validation import _install_security_state, _restore_security_state

import web
from web import app
from web.service.filament import FilamentStore, _sanitize_text

JS = (Path(__file__).resolve().parents[1] / "static" / "ankersrv.js").read_text(encoding="utf-8")
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


# --- filament validation -------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    return FilamentStore(tmp_path / "filaments.db")


@pytest.mark.parametrize(
    "value",
    [
        "<img src=x onerror=y()>",
        "1.75mm",
        "",
        [1],
        {"a": 1},
        float("nan"),
        float("inf"),
    ],
)
def test_numeric_fields_reject_non_numbers(store, value):
    with pytest.raises(ValueError):
        store.create({"name": "PLA", "filament_diameter": value})


def test_numeric_strings_are_converted(store):
    created = store.create({"name": "PLA", "filament_diameter": "1.75", "flow_rate": "98"})
    assert created["filament_diameter"] == pytest.approx(1.75)
    assert created["flow_rate"] == 98


@pytest.mark.parametrize("color", ['red" onmouseover="x()', "red", "#12345", "#GGGGGG", "url(x)"])
def test_color_must_be_hex(store, color):
    with pytest.raises(ValueError):
        store.create({"name": "PLA", "color": color})


def test_valid_color_and_update_paths(store):
    p = store.create({"name": "PLA", "color": "#a1B2c3"})
    assert p["color"] == "#a1B2c3"
    with pytest.raises(ValueError):
        store.update(p["id"], {"filament_diameter": "<b>"})
    with pytest.raises(ValueError):
        store.update(p["id"], {"color": "javascript:alert(1)"})


def test_sanitize_leaves_no_angle_brackets():
    assert _sanitize_text("<b>PLA</b><script>alert(1)</script>") == "PLAalert(1)"
    long_tag = "<" + "a" * 1005 + " onload=x()>"
    assert "<" not in _sanitize_text(long_tag) and ">" not in _sanitize_text(long_tag)


# --- static JavaScript guards -----------------------------------------------------------------


def test_no_inline_event_handlers_are_built():
    assert not re.search(r"""\son[a-z]+=["']""", JS), "inline on*= handler in ankersrv.js"


def test_filament_diameter_is_escaped():
    assert "${p.filament_diameter}" not in JS


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed")
def test_escape_html_escapes_all_five_characters():
    body = re.search(
        r"const HTML_ESCAPES = .*?function escapeHtml\(str\) \{.*?\n    \}",
        JS,
        re.DOTALL,
    ).group(0)
    out = subprocess.run(
        [
            "node",
            "-e",
            body + "\nprocess.stdout.write(escapeHtml(`<a href=\"x\" title='y'>&</a>`));",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out == "&lt;a href=&quot;x&quot; title=&#39;y&#39;&gt;&amp;&lt;/a&gt;"


# --- headers and the thumbnail proxy ---------------------------------------------------------


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    try:
        yield app.test_client()
    finally:
        _restore_security_state(*state)


def test_page_csp_forbids_inline_scripts(secured):
    csp = secured.get("/api/health").headers["Content-Security-Policy"]
    script_src = re.search(r"script-src ([^;]*)", csp).group(1)
    assert "'unsafe-inline'" not in script_src
    for directive in ("object-src 'none'", "base-uri 'self'", "frame-ancestors 'self'"):
        assert directive in csp


def _serve(monkeypatch, data, ctype):
    """Fake the validating opener and the public-address check for the thumbnail proxy."""
    opener = type("O", (), {"open": staticmethod(lambda *a, **k: _Remote(data, ctype))})()
    monkeypatch.setattr("urllib.request.build_opener", lambda *handlers: opener)
    monkeypatch.setattr("web.lib.outbound.check_untrusted_url", lambda url, **k: url)


class _Remote(io.BytesIO):
    def __init__(self, data, ctype):
        super().__init__(data)
        self.headers = type("H", (), {"get_content_type": staticmethod(lambda: ctype)})()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.mark.parametrize(
    "data, ctype, ok",
    [
        (PNG, "text/html", True),  # real image, lying header: served as PNG
        (b"<html><script>x()</script>", "text/html", False),
        (b"<svg onload=x()></svg>", "image/svg+xml", False),
        (b"\xff\xd8\xff\xe0" + b"\x00" * 32, "application/octet-stream", True),
    ],
)
def test_thumbnail_proxy_serves_only_sniffed_images(monkeypatch, data, ctype, ok):
    _serve(monkeypatch, data, ctype)
    with app.test_request_context():
        result = web._proxy_preview_image_response("https://example.com/p")
    if not ok:
        assert isinstance(result, tuple) and result[1] >= 400
        return
    assert result.mimetype in {"image/png", "image/jpeg"}
    assert result.headers["X-Content-Type-Options"] == "nosniff"
    assert "sandbox" in result.headers["Content-Security-Policy"]


def test_thumbnail_proxy_caps_size(monkeypatch):
    big = PNG + b"\x00" * (web._PREVIEW_MAX_BYTES + 10)
    _serve(monkeypatch, big, "image/png")
    with app.test_request_context():
        result = web._proxy_preview_image_response("https://example.com/p")
    assert isinstance(result, tuple) and result[1] >= 400
