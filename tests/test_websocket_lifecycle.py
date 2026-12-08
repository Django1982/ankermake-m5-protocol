"""WebSocket handlers end when the client goes away during quiet periods,
and /ws/pppp-state reports a first handshake as "connecting"."""

import contextlib
import json
from types import SimpleNamespace

from test_websockets_and_debug import (
    FakeServices,
    FakeSock,
    _install_app_state,
    _restore_app_state,
    _ws_handler,
)

import web as web_module
import web.lib.service as service_mod
from web.lib.service import RunState, ServiceManager


class _QuietService:
    def __init__(self):
        self.state = RunState.Running
        self.wanted = True
        self.running = True
        self.persistent = True

    def start(self):
        self.wanted = True

    def stop(self):
        self.wanted = False

    def await_ready(self):
        return True

    def await_stopped(self, timeout=None):
        return True

    def shutdown(self):
        pass

    @contextlib.contextmanager
    def tap(self, handler):
        yield self


def test_stream_ends_when_the_client_is_gone_and_nothing_is_sent(monkeypatch):
    monkeypatch.setattr(service_mod.atexit, "register", lambda fn: None)
    monkeypatch.setattr(service_mod, "_STREAM_POLL_SEC", 0.01)
    mgr = ServiceManager()
    mgr.register("svc", _QuietService())
    checks = []

    def keep_streaming():
        checks.append(True)
        return len(checks) < 3

    items = list(mgr.stream("svc", keep_streaming=keep_streaming))

    assert items == []
    assert len(checks) == 3
    assert mgr.refs["svc"] == 0, "the borrow must be released"


class _RecordingServices(FakeServices):
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.stream_kwargs = {}

    def stream(self, name, **kwargs):
        self.stream_kwargs[name] = kwargs
        yield from ()


def test_mqtt_and_video_websockets_stop_streaming_for_a_closed_socket():
    videoqueue = SimpleNamespace(viewer_connected=lambda: None, viewer_disconnected=lambda: None)
    mqtt_name = web_module.mqtt_service_name(0)
    services = _RecordingServices(
        borrowed={"videoqueue": videoqueue},
        svcs={"videoqueue": videoqueue},
        refs={"videoqueue": 0},
    )
    old_values, old_svc = _install_app_state(web_module, svc=services)
    try:
        mqtt_sock, video_sock = FakeSock(), FakeSock()
        _ws_handler(web_module, "mqtt")(mqtt_sock)
        _ws_handler(web_module, "video")(video_sock)
    finally:
        _restore_app_state(web_module, old_values, old_svc)

    for name, sock in ((mqtt_name, mqtt_sock), ("videoqueue", video_sock)):
        keep = services.stream_kwargs[name].get("keep_streaming")
        assert callable(keep), name
        sock.connected = True
        assert keep() is True
        sock.connected = False
        assert keep() is False


def _run_pppp_state(monkeypatch, sock, pppp, max_sleeps=50):
    sleeps = []

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= max_sleeps:
            raise RuntimeError("handler never noticed the closed socket")

    with web_module.app.pppp_probe_lock:
        web_module.app.pppp_probe = {
            "result": None,
            "last_time": 0.0,
            "fail_count": 0,
            "thread": None,
            "client_count": 0,
        }
    mqtt_name = web_module.mqtt_service_name(0)
    services = FakeServices(svcs={"pppp": pppp, mqtt_name: SimpleNamespace(last_message_time=0.0)})
    old_values, old_svc = _install_app_state(web_module, svc=services)
    monkeypatch.setattr("web._maybe_start_pppp_probe", lambda reason="scheduled", printer_index=None: None)
    monkeypatch.setattr("web.time.time", lambda: 100.0)
    monkeypatch.setattr("web.time.sleep", fake_sleep)
    try:
        _ws_handler(web_module, "pppp_state")(sock)
    finally:
        _restore_app_state(web_module, old_values, old_svc)
        with web_module.app.pppp_probe_lock:
            client_count = web_module.app.pppp_probe["client_count"]
            web_module.app.pppp_probe["client_count"] = 0
    return sleeps, client_count


class _ClosingSock(FakeSock):
    """Connected until the first message is sent, then the client leaves."""

    def __init__(self):
        super().__init__()
        self.connected = True

    def send(self, data):
        super().send(data)
        self.connected = False


def test_pppp_state_ends_when_the_client_leaves_during_a_steady_state(monkeypatch):
    sock = _ClosingSock()
    sleeps, client_count = _run_pppp_state(monkeypatch, sock, SimpleNamespace(connected=False, wanted=False))
    assert len(sleeps) < 5
    assert client_count == 0


def test_pppp_state_reports_connecting_during_the_first_handshake(monkeypatch):
    sock = FakeSock(close_after_sends=1)
    _run_pppp_state(monkeypatch, sock, SimpleNamespace(connected=False, wanted=True))
    assert json.loads(sock.sent[0]) == {"status": "connecting", "source": "service"}
