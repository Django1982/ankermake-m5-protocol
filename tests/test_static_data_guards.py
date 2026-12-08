import hashlib
import json
from pathlib import Path

from cli.countrycodes import country_codes


def test_countrycodes_snapshot_guard():
    normalized = json.dumps(country_codes, sort_keys=True, separators=(",", ":"))
    by_code = {entry["c"]: entry["n"] for entry in country_codes}

    assert len(country_codes) == 249
    assert by_code["DE"] == "Germany"
    assert by_code["US"] == "United States"
    assert by_code["JP"] == "Japan"
    assert (
        hashlib.sha256(normalized.encode()).hexdigest()
        == "efe89ec0eb41a86eeb0b1254ccc5c8f3868f1194120984d8b306584a7d11a037"
    )


_STATIC = Path(__file__).resolve().parent.parent / "static"


def _ankersrv_js():
    return (_STATIC / "ankersrv.js").read_text(encoding="utf-8")


def test_ui_never_reports_http_errors_with_status_text():
    """FEAT-01 / ARCH-11 / QUAL-08: resp.statusText is always empty over HTTP/2 (RFC 9113 has
    no reason phrase), so "HTTP Error 401: " told the user nothing. Failed requests must show
    the server's JSON ``error`` and fall back to the status code."""
    js = _ankersrv_js()
    assert "resp.statusText" not in js
    assert "HTTP Error ${" not in js
    assert "function httpErrorMessage(resp, data)" in js
    assert js.count("httpErrorMessage(") >= 11  # the definition plus every converted call site
    for line in js.splitlines():
        if '"Unknown error"' in line:
            assert "resp.status" in line, line.strip()


def _run_node(script):
    import shutil
    import subprocess

    node = shutil.which("node")
    if node is None:
        import pytest

        pytest.skip("node is not installed")
    return subprocess.run([node, "-e", script], capture_output=True, text=True, timeout=30, check=True).stdout


def test_http_error_message_prefers_server_error_and_falls_back_to_status():
    import re

    js = _ankersrv_js()
    match = re.search(r"^    function httpErrorMessage\(resp, data\) \{\n.*?^    \}\n", js, re.MULTILINE | re.DOTALL)
    assert match, "httpErrorMessage() not found at closure level"
    script = (
        match.group(0)
        + """
const cases = [
  [{status: 401, statusText: ""}, {error: "Unauthorized: valid API key required"}],
  [{status: 502, statusText: ""}, {}],
  [{status: 500, statusText: ""}, null],
  [{status: 404, statusText: "NOT FOUND"}, {error: ""}],
  [{status: 400, statusText: ""}, "not json"],
];
console.log(JSON.stringify(cases.map(([r, d]) => httpErrorMessage(r, d))));
"""
    )
    assert json.loads(_run_node(script)) == [
        "Unauthorized: valid API key required",
        "HTTP 502",
        "HTTP 500",
        "HTTP 404",
        "HTTP 400",
    ]


def test_autolevel_progress_label_is_english():
    """The auto-leveling progress label was left in German ("Punkt")."""
    js = _ankersrv_js()
    assert "Punkt" not in js
    assert "Auto-Leveling… Point ${escapeHtml(point)} / ${total}" in js
