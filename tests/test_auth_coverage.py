"""Route-by-route authentication coverage (SEC-05).

With an API key configured, every ``/api/`` GET requires authentication unless it is on the
explicit public allowlist, and ``/`` renders no account or printer data to an unauthenticated
browser.  The table is built from the real ``app.url_map``, so a new route cannot become public
by being forgotten (the old design protected GETs only when listed).
"""

import pytest
from test_security_validation import (
    _auth_headers,
    _install_security_state,
    _restore_security_state,
)
from werkzeug.routing import Rule

import web
from web import app

# Placeholder values for URL converters, so parameterised routes can be requested.
CONVERTER_SAMPLES = {
    "integer": "1",
    "int": "1",
    "default": "x",
    "string": "x",
    "path": "x/y",
}


def _sample_path(rule: Rule) -> str:
    """Build a concrete path for ``rule`` with a placeholder for each argument."""
    values = {}
    for arg in rule.arguments:
        conv = rule._converters.get(arg)
        kind = type(conv).__name__.replace("Converter", "").lower() if conv else "default"
        values[arg] = CONVERTER_SAMPLES.get(kind, "x")
    _domain, path = rule.build(values, append_unknown=False)
    return path


def _api_get_rules():
    for rule in app.url_map.iter_rules():
        if "GET" in rule.methods and rule.rule.startswith("/api/"):
            yield rule


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    try:
        yield app.test_client()
    finally:
        _restore_security_state(*state)


def test_public_allowlist_is_small_and_explicit():
    assert web._PUBLIC_API_GET_PATHS == {"/api/health", "/api/version"}


@pytest.mark.parametrize("rule", list(_api_get_rules()), ids=lambda r: r.rule)
def test_every_api_get_requires_auth_unless_public(secured, rule):
    path = _sample_path(rule)
    status = secured.get(path).status_code
    if rule.rule in web._PUBLIC_API_GET_PATHS:
        assert status != 401, f"{rule.rule} is on the public allowlist but returned 401"
    else:
        assert status == 401, f"GET {rule.rule} ({path}) returned {status} without authentication"


@pytest.mark.parametrize("path", ["/api/files/printer", "/api/printer/alerts"])
def test_previously_unprotected_paths_now_require_auth(secured, path):
    assert secured.get(path).status_code == 401
    assert secured.get(path, headers=_auth_headers()).status_code != 401


SENSITIVE = [
    "user@example.com",
    "SN1",
    "192.168.1.10",
    "aabbccddeeff",
    "AA:BB:CC:DD:EE:FF",
    "duid-SN1",
    "api.example",
    "p2p.example",
    "user-1",
    "token",
]


def test_root_renders_no_account_or_printer_data_when_unauthenticated(secured):
    resp = secured.get("/")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    leaked = [s for s in SENSITIVE if s in body]
    assert not leaked, f"unauthenticated / leaked: {leaked}"
    assert str(web.ROOT_DIR) not in body
    assert "apikey" in body.lower(), "the locked page should explain how to sign in"


def test_root_renders_full_ui_when_authenticated(secured):
    resp = secured.get("/", headers=_auth_headers())
    assert resp.status_code == 200
    assert "SN1" in resp.get_data(as_text=True)


def test_root_renders_full_ui_when_no_api_key_configured(secured):
    app.config["api_key"] = None
    resp = secured.get("/")
    assert resp.status_code == 200
    assert "SN1" in resp.get_data(as_text=True)
