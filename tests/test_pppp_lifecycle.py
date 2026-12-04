"""PPPP/MQTT connection lifecycle: threads always signal `stopped`, sockets
are closed on every failure path, and MQTT disconnects cleanly."""

import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from libflagship.pppp import Duid, PktDrw
from libflagship.ppppapi import AnkerPPPPBaseApi, PPPPState

PEER = ("192.0.2.10", 32108)


def _duid():
    return Duid(prefix="ABCDEF1", serial=123456, check="CHK01")


class _ScriptedSocket:
    """recvfrom() yields scripted items; an exception instance is raised."""

    def __init__(self, items):
        self._items = list(items)
        self._lock = threading.Lock()
        self.drained = threading.Event()
        self.sent = []
        self.closed = False
        self._timeout = None

    def gettimeout(self):
        return self._timeout

    def settimeout(self, timeout):
        self._timeout = timeout

    def recvfrom(self, size):
        with self._lock:
            item = self._items.pop(0) if self._items else None
        if item is None:
            self.drained.set()
            raise TimeoutError
        if isinstance(item, BaseException):
            raise item
        return item, PEER

    def sendto(self, data, addr):
        self.sent.append(data)
        return len(data)

    def close(self):
        self.closed = True


def _api(items):
    sock = _ScriptedSocket(items)
    api = AnkerPPPPBaseApi(sock, _duid(), PEER)
    api.state = PPPPState.Connected
    return api, sock


def test_run_survives_malformed_datagrams_and_stops_cleanly():
    api, sock = _api([b"\x00\x01\x02\x03garbage", PktDrw(chan=9, index=1, data=b"x").pack()])
    api.start()
    assert sock.drained.wait(2.0)
    assert api.is_alive(), "a malformed datagram must not kill the PPPP thread"
    assert api.stop(timeout=2.0) is True
    assert api.stopped.is_set()


def test_run_sets_stopped_when_the_socket_fails():
    api, sock = _api([OSError("socket closed")])
    api.start()
    api.join(2.0)
    assert not api.is_alive()
    assert api.stopped.is_set()


def test_run_sets_stopped_when_final_close_cannot_be_sent():
    api, sock = _api([])
    api.start()
    assert sock.drained.wait(2.0)
    api.state = PPPPState.Disconnected  # send(PktClose()) raises in this state
    assert api.stop(timeout=2.0) is True


def test_stop_is_bounded_when_the_thread_never_signals():
    api, _ = _api([])
    assert api.stop(timeout=0.01) is False


# -- FileTransferService ------------------------------------------------------

class _Borrow:
    def __enter__(self):
        return SimpleNamespace(history=None, mark_pending_print_start=lambda *a, **k: None)

    def __exit__(self, *exc):
        return False


class _NullCfg:
    @contextmanager
    def open(self):
        yield None


@pytest.mark.parametrize("fail", [False, True])
def test_send_bytes_closes_the_pppp_socket(monkeypatch, fail):
    from web import app
    from web.service.filetransfer import FileTransferService

    sock = SimpleNamespace(closed=False)
    sock.close = lambda: setattr(sock, "closed", True)
    stops = []
    api = SimpleNamespace(
        sock=sock,
        aabb_request=lambda *a, **k: None,
        stop=lambda timeout=None: stops.append(timeout) or True,
    )

    def fake_send(*args, **kwargs):
        if fail:
            raise OSError("transfer broke")

    svc = object.__new__(FileTransferService)
    svc._notify_upload = lambda payload: None
    svc._notify_apprise_upload = lambda *a, **k: None
    monkeypatch.setattr("web.service.filetransfer.borrow_mqtt", lambda idx=None: _Borrow())
    monkeypatch.setattr("web.service.filetransfer.cli.pppp.pppp_open", lambda *a, **k: api)
    monkeypatch.setattr("web.service.filetransfer.cli.pppp.pppp_send_file", fake_send)
    monkeypatch.setitem(app.config, "config", _NullCfg())
    monkeypatch.setitem(app.config, "pppp_dump", None)
    monkeypatch.setitem(app.config, "printer_index", 0)

    if fail:
        with pytest.raises(ConnectionError):
            svc.send_bytes(b"G28\n", "a.gcode", "user", start_print=False)
    else:
        svc.send_bytes(b"G28\n", "a.gcode", "user", start_print=False)

    assert stops and stops[0] is not None, "api.stop() must be bounded"
    assert sock.closed


# -- cli.pppp.pppp_open --------------------------------------------------------

def test_pppp_open_closes_socket_when_lan_search_cannot_be_sent(monkeypatch):
    import cli.pppp

    sock = _ScriptedSocket([])
    sock.sendto = lambda data, addr: (_ for _ in ()).throw(OSError("network unreachable"))
    api = AnkerPPPPBaseApi(sock, _duid(), PEER)
    printer = SimpleNamespace(name="P", p2p_duid="ABCDEF1-123456-CHK01")

    class _Cfg:
        @contextmanager
        def open(self):
            yield SimpleNamespace(printers=[printer])

    monkeypatch.setattr(cli.pppp, "pppp_resolve_printer_ip", lambda *a, **k: PEER[0])
    monkeypatch.setattr(cli.pppp.AnkerPPPPApi, "open_lan", classmethod(lambda cls, duid, host: api))
    with pytest.raises(OSError):
        cli.pppp.pppp_open(_Cfg(), 0, timeout=1)
    assert sock.closed


# -- PPPPService.worker_start --------------------------------------------------

@pytest.mark.parametrize("failure", [ConnectionResetError(), OSError("boom")])
def test_pppp_service_closes_socket_when_handshake_fails(monkeypatch, failure):
    import web
    from web import app
    from web.lib.service import ServiceRestartSignal
    from web.service import pppp as pppp_mod

    sock = _ScriptedSocket([failure])
    api = AnkerPPPPBaseApi(sock, _duid(), PEER)
    printer = SimpleNamespace(name="P", p2p_duid="ABCDEF1-123456-CHK01")

    class _Cfg:
        @contextmanager
        def open(self):
            yield SimpleNamespace(printers=[printer])

    monkeypatch.setitem(app.config, "config", _Cfg())
    monkeypatch.setitem(app.config, "pppp_dump", None)
    monkeypatch.setattr(pppp_mod.cli.pppp, "pppp_resolve_printer_ip", lambda *a, **k: PEER[0])
    monkeypatch.setattr(
        pppp_mod.AnkerPPPPAsyncApi, "open_lan", classmethod(lambda cls, duid, host: api)
    )
    svc = pppp_mod.PPPPService(printer_index=0)
    with pytest.raises((ServiceRestartSignal, OSError)):
        svc.worker_start()
    assert sock.closed
    assert getattr(svc, "_api", None) is None


# -- MqttQueue.worker_stop -----------------------------------------------------

def test_mqtt_worker_stop_disconnects_client():
    from web.service.mqtt import MqttQueue

    calls = []
    queue = object.__new__(MqttQueue)
    queue._ha = None
    queue._timelapse = None
    queue.client = SimpleNamespace(disconnect=lambda: calls.append("disconnect"))
    queue.worker_stop()
    assert calls == ["disconnect"]
    assert not hasattr(queue, "client")


def test_mqtt_base_client_disconnect_calls_paho():
    from libflagship.mqttapi import AnkerMQTTBaseClient

    calls = []
    paho = SimpleNamespace(disconnect=lambda: calls.append("disconnect"))
    client = AnkerMQTTBaseClient("SN", paho, b"0" * 16)
    client._connected = True
    client.disconnect()
    assert calls == ["disconnect"]
    assert client._connected is False
