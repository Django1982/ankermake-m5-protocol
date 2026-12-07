"""Fixes for the review of PR #3 (Codex, Cursor Bugbot)."""

import contextlib
import threading
from types import SimpleNamespace

import pytest

import cli.pppp
from web.service.homeassistant import HomeAssistantService

from test_homeassistant_service import FakeConfigManager, FakeMQTTClient, _service_config


def _ha():
    return HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")


def test_stop_waits_for_inflight_camera_registration_before_unregistering(monkeypatch):
    """Registration runs off the paho thread; stop() must not unregister before it finishes,
    or the entry it creates afterwards outlives the service."""
    svc = _ha()
    started, release = threading.Event(), threading.Event()
    created, deleted = [], []

    def slow_register():
        started.set()
        release.wait(5)
        svc._ha_mjpeg_entry_id = "entry-1"
        created.append("entry-1")

    monkeypatch.setattr(svc, "_register_ha_mjpeg_camera", slow_register)
    monkeypatch.setattr(svc, "_unregister_ha_mjpeg_camera", lambda: deleted.append(svc._ha_mjpeg_entry_id))
    client = FakeMQTTClient()
    svc._client = client
    svc._on_connect(client, None, None, 0)
    assert started.wait(2)
    threading.Timer(0.2, release.set).start()
    svc.stop()
    assert created == ["entry-1"] and deleted == ["entry-1"]


def test_on_connect_for_a_stopped_client_is_ignored(monkeypatch):
    """A paho reconnect that fires after stop() handed the client over must not bring the
    bridge back online or start a new availability thread."""
    svc = _ha()
    registered = []
    monkeypatch.setattr(svc, "_register_ha_mjpeg_camera", lambda: registered.append(1))
    old = FakeMQTTClient()
    svc._client = None  # stop() already swapped it out
    svc._on_connect(old, None, None, 0)
    assert not svc._connected and not registered and not old.published


class _Dumper:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class _Sock:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


def test_release_closes_socket_and_dump_file():
    api = SimpleNamespace(sock=_Sock(), dumper=_Dumper())
    cli.pppp._release_lan_api(api)
    assert api.sock.closed and api.dumper.closed
    cli.pppp._release_lan_api(SimpleNamespace(sock=_Sock()))  # no dumper: fine


@pytest.mark.parametrize("fail_connect", [True, False])
def test_pppp_open_closes_the_dump_file_on_every_failure(monkeypatch, fail_connect):
    apis = []

    class Api:
        def __init__(self):
            self.sock, self.dumper, self.state = _Sock(), None, None
            self.stopped = threading.Event()
            apis.append(self)

        def set_dumper(self, d):
            self.dumper = d

        def connect_lan_search(self):
            if fail_connect:
                raise OSError("no route")

        def start(self):
            self.stopped.set()  # the printer closes the session at once

        def stop(self, timeout=None):
            self.stopped.set()

    printer = SimpleNamespace(name="P", p2p_duid="X")
    cfg = SimpleNamespace(printers=[printer])
    config = SimpleNamespace(open=lambda: contextlib.nullcontext(cfg))
    monkeypatch.setattr(cli.pppp, "pppp_resolve_printer_ip", lambda *a, **k: "192.0.2.10")
    monkeypatch.setattr(cli.pppp.Duid, "from_string", staticmethod(lambda s: s))
    monkeypatch.setattr(cli.pppp.AnkerPPPPApi, "open_lan", staticmethod(lambda duid, host: Api()))
    monkeypatch.setattr(cli.pppp.PacketWriter, "open", classmethod(lambda cls, f, append=True: _Dumper()))
    with pytest.raises((OSError, ConnectionRefusedError)):
        cli.pppp.pppp_open(config, 0, timeout=None, dumpfile="/dev/null")
    assert apis and all(a.sock.closed and a.dumper.closed for a in apis)


def test_manual_snapshot_timestamp_is_offset_aware():
    import inspect

    import web

    src = inspect.getsource(web.app_api_snapshot)
    assert "taken_at = datetime.now().astimezone()" in src


def test_reconnect_does_not_start_a_second_registration(monkeypatch):
    svc = _ha()
    release = threading.Event()
    calls = []

    def slow_register():
        calls.append(1)
        release.wait(5)

    monkeypatch.setattr(svc, "_register_ha_mjpeg_camera", slow_register)
    monkeypatch.setattr(svc, "_unregister_ha_mjpeg_camera", lambda: None)
    client = FakeMQTTClient()
    svc._client = client
    svc._on_connect(client, None, None, 0)
    first = svc._camera_register_thread
    svc._on_connect(client, None, None, 0)  # broker reconnect while registering
    assert svc._camera_register_thread is first
    release.set()
    svc.stop()
    assert calls == [1] and not first.is_alive()
