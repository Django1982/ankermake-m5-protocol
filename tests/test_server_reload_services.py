"""/api/ankerctl/server/reload re-registers services for the current printers (BUG-18)."""

from contextlib import contextmanager
from datetime import datetime

import pytest

import web as web_module
from cli.model import Account, Config, Printer
from web import app


def _printer(sn, model="V8111"):
    return Printer(
        id=sn,
        sn=sn,
        name=f"Printer {sn}",
        model=model,
        create_time=datetime(2024, 1, 1, 12, 0, 0),
        update_time=datetime(2024, 1, 1, 12, 0, 0),
        wifi_mac="aabbccddeeff",
        ip_addr="",
        mqtt_key=b"\x01\x02",
        api_hosts=["api.example"],
        p2p_hosts=["p2p.example"],
        p2p_duid=f"duid-{sn}",
        p2p_key="not-a-real-key",
    )


class _FakeConfigManager:
    def __init__(self, cfg):
        self.cfg = cfg

    @contextmanager
    def open(self):
        yield self.cfg

    @contextmanager
    def modify(self):
        yield self.cfg


class _FakeServices:
    def __init__(self, svcs):
        self.svcs = dict(svcs)
        self.calls = []

    def restart_all(self, await_ready=False):
        self.calls.append("restart_all")


@pytest.fixture
def reload_env(monkeypatch):
    saved = {
        key: app.config.get(key)
        for key in (
            "config",
            "login",
            "printer_index",
            "video_supported",
            "unsupported_device",
        )
    }
    old_svc = app.svc
    registered = []

    def fake_register_services(flask_app):
        registered.append(flask_app)
        flask_app.svc.calls.append("register_services")

    monkeypatch.setattr(web_module, "register_services", fake_register_services)

    def setup(printers, printer_index, svcs):
        cfg = Config(
            account=Account(
                auth_token="token",
                region="us",
                user_id="user-1",
                email="user@example.com",
                country="US",
            ),
            printers=printers,
        )
        app.config["config"] = _FakeConfigManager(cfg)
        app.config["login"] = True
        app.config["printer_index"] = printer_index
        app.svc = _FakeServices(svcs)
        return app.svc

    yield setup, registered

    app.svc = old_svc
    for key, value in saved.items():
        app.config[key] = value


def _reload(client=None):
    """GET the reload URL with a one-time token, as ankerctl's own redirects issue it (SEC-12)."""
    client = client or app.test_client()
    with client.session_transaction() as sess:
        sess["reload_token"] = "test-token"
    return client.get("/api/ankerctl/server/reload?token=test-token")


def test_reload_registers_services_even_when_some_already_exist(reload_env):
    setup, registered = reload_env
    svc = setup([_printer("SN1"), _printer("SN2")], 0, {"mqttqueue:0": object()})

    response = _reload()

    assert response.status_code == 302
    assert registered == [app]
    assert svc.calls == ["register_services", "restart_all"]


def test_reload_registers_services_when_none_exist(reload_env):
    setup, registered = reload_env
    svc = setup([_printer("SN1")], 0, {})

    _reload()

    assert registered == [app]
    assert svc.calls == ["register_services", "restart_all"]


def test_reload_clamps_out_of_range_printer_index(reload_env):
    setup, _ = reload_env
    setup([_printer("SN1")], 2, {"mqttqueue:0": object(), "mqttqueue:2": object()})

    _reload()

    assert app.config["printer_index"] == 0
    assert app.config["video_supported"] is True
    assert app.config["unsupported_device"] is False
