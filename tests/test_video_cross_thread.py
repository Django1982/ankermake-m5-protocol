"""VideoQueue, AppriseNotifier and FileTransferService cross-thread state."""

import threading
import time
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from libflagship.pppp import Duid, PktP2pRdy
from libflagship.ppppapi import AnkerPPPPBaseApi
from web.lib.service import RunState
from web.service.video import VideoQueue


def _blocked_while_held(lock, fn):
    """True if fn() cannot complete while `lock` is held by this thread."""
    done = threading.Event()

    def target():
        fn()
        done.set()

    with lock:
        t = threading.Thread(target=target, daemon=True)
        t.start()
        blocked = not done.wait(0.2)
    t.join(2.0)
    return blocked and done.is_set()


def _video_queue():
    vq = object.__new__(VideoQueue)
    vq.printer_index = 0
    vq._lock = threading.Lock()
    vq.video_enabled = False
    vq.timelapse_enabled = False
    vq.light_control_enabled = False
    vq._viewer_count = 0
    vq._pending_disable = False
    vq.state = RunState.Stopped
    vq.wanted = False
    vq.persistent = False
    vq.starts = []
    vq.start = lambda: vq.starts.append(True)
    vq._clear_live_state = lambda: None
    return vq


@pytest.mark.parametrize("setter", ["set_timelapse_enabled", "set_light_control_enabled"])
def test_flag_setters_take_the_video_lock(setter):
    vq = _video_queue()
    assert _blocked_while_held(vq._lock, lambda: getattr(vq, setter)(True))
    assert vq.starts == [True]
    assert vq.persistent is True


def test_new_pppp_connection_is_detected_even_if_the_api_object_is_reused():
    api = object()
    pppp = SimpleNamespace(_api=api, connection_generation=1)
    token = VideoQueue._pppp_api_token(pppp)
    pppp.connection_generation = 2  # reconnected; CPython may reuse the address
    assert VideoQueue._pppp_api_token(pppp) != token


class _OneShotSocket:
    def __init__(self, data):
        self._items = [data]
        self._timeout = None

    def gettimeout(self):
        return self._timeout

    def settimeout(self, timeout):
        self._timeout = timeout

    def recvfrom(self, size):
        if not self._items:
            raise TimeoutError
        return self._items.pop(0), ("192.0.2.10", 32108)

    def sendto(self, data, addr):
        return len(data)

    def close(self):
        pass


def test_pppp_service_counts_connections(monkeypatch):
    from web import app
    from web.service import pppp as pppp_mod

    duid = Duid(prefix="ABCDEF1", serial=123456, check="CHK01")
    printer = SimpleNamespace(name="P", p2p_duid="ABCDEF1-123456-CHK01")

    class _Cfg:
        @contextmanager
        def open(self):
            yield SimpleNamespace(printers=[printer])

    monkeypatch.setitem(app.config, "config", _Cfg())
    monkeypatch.setitem(app.config, "pppp_dump", None)
    monkeypatch.setattr(pppp_mod.cli.pppp, "pppp_resolve_printer_ip", lambda *a, **k: "192.0.2.10")
    monkeypatch.setattr(
        pppp_mod.AnkerPPPPAsyncApi, "open_lan",
        classmethod(lambda cls, d, host: AnkerPPPPBaseApi(
            _OneShotSocket(PktP2pRdy(duid).pack()), duid, ("192.0.2.10", 32108))),
    )
    svc = pppp_mod.PPPPService(printer_index=0)
    svc.worker_start()
    first = svc.connection_generation
    svc._force_close_api()
    svc.worker_start()
    assert svc.connection_generation == first + 1


def test_snapshot_starts_video_before_turning_the_light_on(monkeypatch):
    import web as web_module
    import web.camera as web_camera
    from web.notifications import AppriseNotifier

    calls = []

    class FakeVideoQueue:
        saved_light_state = None
        video_enabled = False
        wanted = True
        state = RunState.Running
        last_frame_at = time.monotonic()

        def set_video_enabled(self, enabled):
            calls.append(("video", enabled))
            self.video_enabled = enabled

        def api_light_state(self, state):
            calls.append(("light", state))

    vq = FakeVideoQueue()

    def fake_capture(camera_settings, ffmpeg_path, out_path, **kwargs):
        calls.append(("capture",))
        with open(out_path, "wb") as fh:
            fh.write(b"jpeg")

    monkeypatch.setattr(web_module, "_resolve_camera_settings",
                        lambda printer_index=None: {"effective_source": web_camera.CAMERA_SOURCE_PRINTER})
    monkeypatch.setattr(web_module, "_ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(web_module, "get_video_service", lambda printer_index=None: vq)
    monkeypatch.setattr(web_module, "_local_web_host_port", lambda: ("127.0.0.1", 4470))
    monkeypatch.setattr(web_camera, "capture_camera_snapshot_to_file", fake_capture)
    monkeypatch.setattr("web.notifications.time.sleep", lambda seconds: calls.append(("sleep", seconds)))

    notifier = AppriseNotifier(None, settings={"progress": {"snapshot_light": True}})
    notifier._schedule_snapshot_disable = lambda was_enabled: None
    result = notifier._capture_live_snapshot()
    try:
        assert result is not None
        assert calls.index(("video", True)) < calls.index(("light", True))
        assert calls.index(("light", True)) < calls.index(("sleep", 1.5)) < calls.index(("capture",))
    finally:
        import os
        if result:
            os.remove(result)


class _NullCfg:
    @contextmanager
    def open(self):
        yield None


def test_upload_notification_is_sent_after_the_session_is_released(monkeypatch):
    from web import app
    from web.service import filetransfer as ft

    state = {"held": False}
    seen = []

    @contextmanager
    def fake_reserve(index):
        state["held"] = True
        try:
            yield
        finally:
            state["held"] = False

    class FakeNotifier:
        def __init__(self, config, printer_index=None):
            self.printer_index = printer_index

        def send(self, event, payload=None):
            seen.append((state["held"], self.printer_index))

    class _Borrow:
        def __enter__(self):
            return SimpleNamespace(history=None)

        def __exit__(self, *exc):
            return False

    api = SimpleNamespace(sock=SimpleNamespace(close=lambda: None),
                          aabb_request=lambda *a, **k: None,
                          stop=lambda timeout=None: True)
    monkeypatch.setattr(ft, "reserve_session", fake_reserve)
    monkeypatch.setattr(ft, "AppriseNotifier", FakeNotifier)
    monkeypatch.setattr(ft, "borrow_mqtt", lambda idx=None: _Borrow())
    monkeypatch.setattr(ft.cli.pppp, "pppp_open", lambda *a, **k: api)
    monkeypatch.setattr(ft.cli.pppp, "pppp_send_file", lambda *a, **k: None)
    monkeypatch.setitem(app.config, "config", _NullCfg())
    monkeypatch.setitem(app.config, "pppp_dump", None)
    monkeypatch.setitem(app.config, "printer_index", 0)

    svc = object.__new__(ft.FileTransferService)
    svc._notify_upload = lambda payload: None
    svc._notifier = FakeNotifier(None)
    svc.send_bytes(b"G28\n", "a.gcode", "user", start_print=False, printer_index=1)

    assert seen == [(False, 1)]
