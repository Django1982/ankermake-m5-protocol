"""Request-handling hardening (SEC-12, SEC-13).

- The service reload is a GET (it is a redirect target after config import), so it now needs
  a one-time token that only ankerctl's own redirects and the Setup button carry; an <img>,
  prefetch or foreign link cannot restart every printer service.
- Authentication runs before the printer-state hooks, so an unauthenticated request gets 401
  and learns nothing about the configuration.
- The G-code motion guard parses commands canonically instead of matching whole tokens.
"""

import pytest
from test_security_validation import (
    API_KEY,
    _install_security_state,
    _restore_security_state,
)

import web
from web import app


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    try:
        yield app.test_client()
    finally:
        _restore_security_state(*state)


# --- SEC-12 -----------------------------------------------------------------------------------


def test_reload_without_token_is_refused(secured, monkeypatch):
    restarted = []
    monkeypatch.setattr(
        app,
        "svc",
        type("S", (), {"restart_all": lambda self, **k: restarted.append(1), "svcs": {}})(),
    )
    secured.get(f"/?apikey={API_KEY}")
    assert secured.get("/api/ankerctl/server/reload").status_code == 403
    assert not restarted


def test_reload_with_issued_token_passes_the_gate_once(secured):
    secured.get(f"/?apikey={API_KEY}")
    with secured.session_transaction() as sess:
        sess["reload_token"] = "tok-123"
    assert secured.get("/api/ankerctl/server/reload?token=tok-123").status_code != 403
    assert secured.get("/api/ankerctl/server/reload?token=tok-123").status_code == 403  # one-time


def test_reload_url_helper_issues_a_token(secured):
    with app.test_request_context():
        from flask import session

        url = web._reload_url()
        assert "token=" in url and session.get("reload_token") in url


def test_auth_is_checked_before_printer_state(tmp_path):
    state = _install_security_state(tmp_path)
    app.config["login"] = None  # no printer configured
    try:
        status = app.test_client().post("/api/printer/gcode", json={"gcode": "M105"}).status_code
    finally:
        _restore_security_state(*state)
    assert status == 401


def test_auth_hooks_run_first():
    funcs = [f.__name__ for f in app.before_request_funcs[None]]
    assert funcs[:2] == ["_check_request_origin", "_check_api_key"]


# --- SEC-13 -----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "line",
    [
        "G0 X10",
        "G1 X10",
        "G00 X10",
        "G01 X10",
        "G1X10",
        "g1 x10",
        "N10 G28",
        "N10 G28*55",
        "G2 X1 Y1 I1",
        "G3",
        "G28",
        "G29",
        "G90",
        "G91",
        "G92 E0",
        "M18",
        "M84",
        "M112",
        "M502",
        "M420 S0",
        "M420 S0.0",
        "M420 S00",
        "M420S0",
        "  G1 X1",
        "(hi) G28",
        "N 10 G28",
        "G1.0 X10",
        "M420 S.0",
        "M420 S-0",
        "M420 S+0",
        "((x) G28",
        "(a (b) M112",
        "N10 ((x) G28",
        "(open G28) G28",
        "(; x) G28",
        "(a;b) M112",
        "N10 (;) G1 X5",
        "G28.1",
        "G1.5 X10",
        "M112.1",
        "G 28",
        "G  1 X10",
        "M 112",
        "M 502",
        "N10 G 28",
        "G(x)28",
        "M(a)1(b)12",
        "M 420 S0",
        "G28.",
        "G28(x).",
        "M112.",
        "M420(x). S0",
        "G1.2.3 X5",
        "G28X",
        "M502abc",
    ],
)
def test_motion_and_reset_commands_blocked_while_printing(line):
    assert web._gcode_unsafe_while_printing(line)


@pytest.mark.parametrize(
    "line",
    [
        "M105",
        "M114",
        "M420 V",
        "M420 S1",
        "M117 G1 in a message",
        "; G1 comment",
        "",
        "   ",
        "M106 S255",
        "G4 P100",
        "M220 S90",
        "(unterminated G28",
        "(( G1 X10",
        "M117 (x (y) G28",
        "M105 ; (x) G28",
        "M114 *12 G28",
        "M420.1 V",
        "M 105",
        "G 4 P100",
        "M 420 V",
        "G280",
        "M1120",
        "G4.",
        "M1050 S1",
    ],
)
def test_harmless_commands_allowed_while_printing(line):
    assert not web._gcode_unsafe_while_printing(line)
