"""Notification templates, secret masking and MQTT TLS (SEC-14).

- Templates substitute ``{name}`` only: no format specifiers (``{f:999999999}`` allocated
  gigabytes) and no attribute or index traversal.
- Settings responses never return the Home Assistant MQTT password, HA token or Apprise key;
  posting the placeholder back keeps the stored value.
- The Home Assistant MQTT connection can use TLS.
"""

import tracemalloc
from types import SimpleNamespace

import pytest
from test_security_validation import (
    _auth_headers,
    _install_security_state,
    _restore_security_state,
)

import web
from libflagship.notifications.apprise_client import AppriseClient
from web import app


def _client(template):
    return AppriseClient(
        {
            "enabled": True,
            "server_url": "http://apprise.lan",
            "key": "k",
            "templates": {"print_finished": template},
        }
    )


@pytest.mark.parametrize(
    "template, expected",
    [
        ("{filename} done", "cube.gcode done"),
        ("{filename.__class__.__name__}", "{filename.__class__.__name__}"),
        ("{filename[0]}", "{filename[0]}"),
        ("{unknown} x", "{unknown} x"),
        ("{{literal}}", "{{literal}}"),
    ],
)
def test_templates_substitute_names_only(template, expected):
    assert _client(template).render_template("print_finished", {"filename": "cube.gcode"}) == expected


def test_format_width_cannot_exhaust_memory():
    tracemalloc.start()
    try:
        out = _client("{filename:999999999}").render_template("print_finished", {"filename": "x"})
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert len(out) < 100 and peak < 1_000_000


@pytest.fixture
def secured(tmp_path):
    state = _install_security_state(tmp_path)
    app.config["config"].cfg.home_assistant = {
        "mqtt_password": "pw-123456",
        "ha_token": "tok-abcdef",
    }
    app.config["config"].cfg.notifications = {"apprise": {"key": "apprise-key-1", "server_url": "http://apprise.lan"}}
    try:
        yield app.test_client()
    finally:
        _restore_security_state(*state)


def test_mqtt_settings_are_masked(secured):
    body = secured.get("/api/settings/mqtt", headers=_auth_headers()).get_data(as_text=True)
    assert "pw-123456" not in body and "tok-abcdef" not in body
    ha = secured.get("/api/settings/mqtt", headers=_auth_headers()).get_json()["home_assistant"]
    assert ha["mqtt_password"] == web._SECRET_MASK and ha["mqtt_password_set"] is True


def test_posting_the_mask_keeps_the_secret(secured):
    resp = secured.post(
        "/api/settings/mqtt",
        json={
            "home_assistant": {
                "mqtt_password": web._SECRET_MASK,
                "mqtt_host": "broker.lan",
            }
        },
        headers=_auth_headers(),
    )
    assert resp.status_code == 200 and "pw-123456" not in resp.get_data(as_text=True)
    assert app.config["config"].cfg.home_assistant["mqtt_password"] == "pw-123456"
    secured.post(
        "/api/settings/mqtt",
        json={"home_assistant": {"mqtt_password": "new-pw-999"}},
        headers=_auth_headers(),
    )
    assert app.config["config"].cfg.home_assistant["mqtt_password"] == "new-pw-999"


def test_apprise_key_is_masked(secured):
    body = secured.get("/api/notifications/settings", headers=_auth_headers()).get_data(as_text=True)
    assert "apprise-key-1" not in body
    secured.post(
        "/api/notifications/settings",
        json={"apprise": {"key": web._SECRET_MASK}},
        headers=_auth_headers(),
    )
    assert app.config["config"].cfg.notifications["apprise"]["key"] == "apprise-key-1"


def test_home_assistant_mqtt_tls_is_applied():
    from web.service.homeassistant import HomeAssistantService

    calls = []
    client = SimpleNamespace(tls_set=lambda **kw: calls.append(kw))
    svc = object.__new__(HomeAssistantService)
    svc._mqtt_tls, svc._mqtt_ca_cert = True, "/etc/ssl/ha-ca.pem"
    svc._apply_tls(client)
    assert calls == [{"ca_certs": "/etc/ssl/ha-ca.pem"}]
    svc._mqtt_tls = False
    svc._apply_tls(client)
    assert len(calls) == 1
