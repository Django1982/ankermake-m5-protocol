import threading

from contextlib import contextmanager
from datetime import datetime
from threading import Event, Lock
from types import SimpleNamespace

import pytest

from cli.model import Account, Config, Printer
from libflagship.pppp import P2PCmdType, P2PSubCmdType
from libflagship.ppppapi import PPPPError, PPPPState
from web import app
from web.lib.service import RunState, ServiceRestartSignal
from web.service.filetransfer import FileTransferService
from web.service.pppp import PPPPService, probe_pppp
from web.service.video import VideoQueue, _INITIAL_FRAME_TIMEOUT, _STALL_TIMEOUT


def _config():
    return Config(
        account=Account(
            auth_token="token",
            region="eu",
            user_id="user-123456",
            email="user@example.com",
        ),
        printers=[
            Printer(
                id="printer-1",
                sn="SN123",
                name="Printer",
                model="V8111",
                create_time=datetime(2024, 1, 1, 12, 0, 0),
                update_time=datetime(2024, 1, 1, 12, 0, 0),
                wifi_mac="aabbccddeeff",
                ip_addr="192.168.1.10",
                mqtt_key=b"\x01\x02",
                api_hosts=["api.example"],
                p2p_hosts=["p2p.example"],
                p2p_duid="duid-1",
                p2p_key="secret",
            )
        ],
    )


class FakeConfigManager:
    def __init__(self, cfg):
        self.cfg = cfg

    @contextmanager
    def open(self):
        yield self.cfg


@contextmanager
def _borrow(value):
    yield value


class FakeFD:
    def __init__(self, peeks, reads):
        self._peeks = list(peeks)
        self._reads = list(reads)
        self.lock = Lock()

    def peek(self, size, timeout=0):
        if self._peeks:
            return self._peeks.pop(0)
        return b""

    def read(self, size, timeout=0):
        if self._reads:
            return self._reads.pop(0)
        return b""


def test_video_queue_worker_start_stop_and_handler(monkeypatch):
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = True
    queue.wanted = True
    queue.handlers = []
    queue.state = RunState.Stopped
    queue.saved_light_state = True
    queue.saved_video_mode = None
    queue.saved_video_profile_id = "hd"
    queue.last_frame_at = None
    queue._live_started_at = None
    queue._last_live_refresh_at = 0.0
    queue._last_no_frame_log_at = 0.0
    queue._last_start_live_at = 0.0
    queue._live_active = False
    queue.api_id = None
    queue._enable_generation = 0
    queue._pppp_ref_held = False
    queue._recycle_pppp_on_restart = False
    queue._awaiting_pppp_recycle = False
    queue._pending_disable = False
    queue._in_place_recovery = False
    queue._pppp_recycle_requested_at = None
    queue._live_auth_data = lambda: {"encryptkey": "secret", "accountId": "user-123456"}
    notifications = []
    queue.notify = lambda msg: notifications.append(msg)

    commands = []
    fake_api = object()
    fake_pppp = SimpleNamespace(
        _api=fake_api,
        connected=True,
        xzyh_handlers=[],
        _handler_lock=__import__("threading").Lock(),
        api_command=lambda command, data=None: commands.append((command, data)),
    )

    puts = []
    old_svc = app.svc
    app.svc = SimpleNamespace(
        get=lambda name, ready=True: fake_pppp,
        put=lambda name, svc=None: puts.append(name),
    )

    class FakeXzyh:
        def __init__(self, cmd):
            self.cmd = cmd

    monkeypatch.setattr("web.service.video.Xzyh", FakeXzyh)
    monkeypatch.setattr("web.service.video.time.monotonic", lambda: 123.0)

    try:
        queue.worker_start()
        queue._handler((1, FakeXzyh(1)))
        queue._handler((1, FakeXzyh(P2PCmdType.APP_CMD_VIDEO_FRAME)))
        queue.wanted = False
        queue.worker_stop()
    finally:
        app.svc = old_svc

    assert queue.pppp is None
    assert queue.api_id is None
    assert puts == ["pppp"]
    assert len(commands) == 4
    assert queue.last_frame_at == 123.0
    assert len(notifications) == 1
    assert notifications[0].cmd == P2PCmdType.APP_CMD_VIDEO_FRAME


def test_video_queue_worker_run_detects_disconnect_api_swap_and_stall(monkeypatch):
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = True
    queue.wanted = True
    queue.handlers = [lambda _: None]
    queue.idle = lambda timeout=None: None
    queue._in_place_recovery = False
    queue._live_started_at = 100.0
    queue.last_frame_at = None
    queue._last_live_refresh_at = 0.0
    queue._last_no_frame_log_at = 0.0
    queue._last_start_live_at = 0.0
    queue._live_active = False
    queue._stall_retry_count = 0
    queue.api_id = 1
    queue.pppp = SimpleNamespace(connected=False, _api=object())

    monkeypatch.setattr("web.service.video.time.sleep", lambda seconds: None)
    queue.worker_run(timeout=0.1)

    queue.pppp = SimpleNamespace(connected=True, _api=object())
    with pytest.raises(ServiceRestartSignal, match="New pppp connection"):
        queue.worker_run(timeout=0.1)

    api = object()
    queue.pppp = SimpleNamespace(connected=True, _api=api)
    queue.api_id = VideoQueue._pppp_api_token(queue.pppp)
    commands = []
    queue.pppp.api_command = lambda command, data=None: commands.append((command, data))
    queue._live_auth_data = lambda: {"encryptkey": "secret", "accountId": "user-123456"}
    times = iter(
        [
            100.0 + _INITIAL_FRAME_TIMEOUT + 1,
            100.0 + _INITIAL_FRAME_TIMEOUT + 1,
            100.0 + _INITIAL_FRAME_TIMEOUT + 1,
        ]
    )
    monkeypatch.setattr("web.service.video.time.monotonic", lambda: next(times))
    queue.worker_run(timeout=0.1)

    assert commands[0][0] == P2PSubCmdType.CLOSE_LIVE
    assert commands[1][0] == P2PSubCmdType.START_LIVE


def test_video_queue_timelapse_only_mode_still_recovers_stalled_video(monkeypatch):
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = False
    queue.timelapse_enabled = True
    queue.wanted = True
    queue.handlers = []
    queue.idle = lambda timeout=None: None
    queue._in_place_recovery = False
    queue._live_started_at = None
    queue.last_frame_at = 100.0
    queue._last_live_refresh_at = 0.0
    queue._last_no_frame_log_at = 0.0
    queue._last_start_live_at = 0.0
    queue._live_active = True
    queue._stall_retry_count = 0
    queue._manual_recovery_requested = False
    queue._manual_recovery_reason = None
    queue._manual_recovery_force_pppp = False
    api = object()
    queue.pppp = SimpleNamespace(connected=True, _api=api)
    queue.api_id = VideoQueue._pppp_api_token(queue.pppp)
    recovery_calls = []

    monkeypatch.setattr("web.service.video.time.sleep", lambda seconds: None)
    monkeypatch.setattr("web.service.video.time.monotonic", lambda: 100.0 + _STALL_TIMEOUT + 1.0)
    monkeypatch.setattr(
        queue,
        "_attempt_stall_recovery",
        lambda pppp, warn_msg, retry_fail_msg, exhaust_msg: recovery_calls.append((warn_msg, exhaust_msg)),
    )

    queue.worker_run(timeout=0.1)

    assert len(recovery_calls) == 1
    assert "No video frames" in recovery_calls[0][0]


def test_video_queue_disable_cancels_recovery_with_connected_viewer():
    import threading

    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = True
    queue.timelapse_enabled = False
    queue.wanted = True
    queue.persistent = True
    queue.state = RunState.Running
    queue._viewer_count = 1
    queue._pending_disable = False
    queue._live_active = True
    queue._live_started_at = 100.0
    queue.last_frame_at = 100.0
    queue._last_start_live_at = 100.0
    queue._last_no_frame_log_at = 100.0
    queue._last_live_refresh_at = 100.0
    queue._stall_retry_count = 2
    queue._awaiting_pppp_recycle = True
    queue._pppp_recycle_requested_at = 100.0
    stop_calls = []

    def stop():
        stop_calls.append(True)
        queue.wanted = False

    queue.stop = stop

    assert queue.set_video_enabled(False) is True

    assert stop_calls == []
    assert queue.video_enabled is False
    assert queue.wanted is True
    assert queue._pending_disable is False
    assert queue._awaiting_pppp_recycle is True
    assert queue._pppp_recycle_requested_at == 100.0
    assert queue._stall_retry_count == 2
    assert queue.persistent is True

    queue.video_enabled = True
    queue.wanted = True
    queue.state = RunState.Stopping
    stop_calls.clear()

    assert queue.set_video_enabled(False) is True

    assert stop_calls == []
    assert queue.wanted is True


def test_video_queue_disable_live_view_keeps_timelapse_stream_running():
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = True
    queue.timelapse_enabled = True
    queue.wanted = True
    queue.persistent = True
    queue.state = RunState.Running
    queue._viewer_count = 1
    queue._pending_disable = False
    queue._live_active = True
    queue._live_started_at = 100.0
    queue.last_frame_at = 100.0
    queue._last_start_live_at = 100.0
    queue._last_no_frame_log_at = 100.0
    queue._last_live_refresh_at = 100.0
    queue._stall_retry_count = 1
    queue._awaiting_pppp_recycle = False
    queue._pppp_recycle_requested_at = None
    stop_calls = []

    queue.stop = lambda: stop_calls.append(True)

    assert queue.set_video_enabled(False) is True

    assert stop_calls == []
    assert queue.video_enabled is False
    assert queue.timelapse_enabled is True
    assert queue.wanted is True
    assert queue.persistent is True
    assert queue.last_frame_at == 100.0


def test_video_queue_release_timelapse_hold_only_stops_without_other_requesters():
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = False
    queue.timelapse_enabled = True
    queue.wanted = True
    queue.persistent = True
    queue.state = RunState.Running
    queue._viewer_count = 0
    queue._pending_disable = False
    queue._live_active = True
    queue._live_started_at = 100.0
    queue.last_frame_at = 100.0
    queue._last_start_live_at = 100.0
    queue._last_no_frame_log_at = 100.0
    queue._last_live_refresh_at = 100.0
    queue._stall_retry_count = 1
    queue._awaiting_pppp_recycle = False
    queue._pppp_recycle_requested_at = None
    stop_calls = []

    def stop():
        stop_calls.append(True)
        queue.wanted = False

    queue.stop = stop

    assert queue.set_timelapse_enabled(False) is True

    assert stop_calls == [True]
    assert queue.timelapse_enabled is False
    assert queue.wanted is False
    assert queue.persistent is False

    queue.video_enabled = True
    queue.timelapse_enabled = True
    queue.wanted = True
    queue.persistent = True
    queue.state = RunState.Running
    queue.last_frame_at = 200.0
    stop_calls.clear()

    assert queue.set_timelapse_enabled(False) is True

    assert stop_calls == []
    assert queue.video_enabled is True
    assert queue.timelapse_enabled is False
    assert queue.wanted is True
    assert queue.persistent is True


def test_video_queue_request_live_recovery_sets_worker_flag(monkeypatch):
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = True
    queue.timelapse_enabled = False
    queue.wanted = True
    queue.state = RunState.Running
    queue._manual_recovery_requested = False
    queue._manual_recovery_reason = None
    queue._manual_recovery_force_pppp = False
    queue._manual_recovery_requested_at = 0.0
    queue._event = Event()

    monkeypatch.setattr("web.service.video.time.monotonic", lambda: 10.0)

    assert queue.request_live_recovery("timelapse stalled", force_pppp_recycle=True) is True
    assert queue._manual_recovery_requested is True
    assert queue._manual_recovery_reason == "timelapse stalled"
    assert queue._manual_recovery_force_pppp is True
    assert queue._event.is_set() is True


def test_video_queue_worker_run_honors_manual_recovery_request(monkeypatch):
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.video_enabled = True
    queue.timelapse_enabled = False
    queue.wanted = True
    queue.handlers = []
    queue.idle = lambda timeout=None: None
    queue._in_place_recovery = False
    queue._live_started_at = 100.0
    queue.last_frame_at = 100.0
    queue._last_live_refresh_at = 0.0
    queue._last_no_frame_log_at = 0.0
    queue._last_start_live_at = 0.0
    queue._live_active = True
    queue._stall_retry_count = 0
    queue._manual_recovery_requested = True
    queue._manual_recovery_reason = "timelapse stalled"
    queue._manual_recovery_force_pppp = False
    api = object()
    queue.pppp = SimpleNamespace(connected=True, _api=api)
    queue.api_id = VideoQueue._pppp_api_token(queue.pppp)
    refresh_calls = []

    monkeypatch.setattr("web.service.video.time.sleep", lambda seconds: None)
    monkeypatch.setattr(
        queue,
        "_attempt_stall_recovery",
        lambda pppp, warn_msg, retry_fail_msg, exhaust_msg: refresh_calls.append(
            (warn_msg, retry_fail_msg, exhaust_msg)
        ),
    )

    queue.worker_run(timeout=0.1)

    assert len(refresh_calls) == 1
    assert "timelapse stalled" in refresh_calls[0][0]
    assert queue._manual_recovery_requested is False


def test_video_queue_api_profile_and_mode_validation():
    queue = object.__new__(VideoQueue)
    queue._lock = threading.Lock()
    queue.pppp = None
    queue.saved_video_mode = None
    queue.saved_video_profile_id = None

    assert queue.api_video_profile("fhd") is False
    assert queue.saved_video_profile_id == "fhd"
    assert queue.api_video_profile("unknown") is False
    assert queue.api_video_mode("bad") is False


def test_pppp_probe_handles_missing_config_and_probe_errors(monkeypatch):
    assert probe_pppp(FakeConfigManager(None), 0) is False
    monkeypatch.setattr(
        "web.service.pppp.cli.pppp.probe_printer_ip",
        lambda printer, ip_addr: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    monkeypatch.setattr("web.service.pppp.cli.pppp.lan_search", lambda config: [])
    assert probe_pppp(FakeConfigManager(_config()), 0) is False


def test_pppp_status_probe_requires_real_response_not_saved_ip_fallback(monkeypatch):
    monkeypatch.setattr("web.service.pppp.cli.pppp.probe_printer_ip", lambda printer, ip_addr: False)
    monkeypatch.setattr("web.service.pppp.cli.pppp.lan_search", lambda config: [])

    assert probe_pppp(FakeConfigManager(_config()), 0) is False


def test_pppp_status_probe_accepts_lan_discovery_match(monkeypatch):
    monkeypatch.setattr("web.service.pppp.cli.pppp.probe_printer_ip", lambda printer, ip_addr: False)
    monkeypatch.setattr(
        "web.service.pppp.cli.pppp.lan_search",
        lambda config: [{"duid": "duid-1", "ip_addr": "192.168.1.10", "persisted": False}],
    )

    assert probe_pppp(FakeConfigManager(_config()), 0) is True


def test_pppp_service_api_command_and_connected_property():
    svc = object.__new__(PPPPService)
    with pytest.raises(ConnectionError, match="No pppp connection"):
        svc.api_command(123)
    svc._api = None
    with pytest.raises(ConnectionError, match="No pppp connection"):
        svc.api_command(123)
    assert svc.connected is False

    sent = []
    svc._api = SimpleNamespace(
        state=None,
        send_xzyh=lambda payload, cmd=None, block=None: sent.append((payload, cmd, block)) or "ok",
    )
    assert svc.connected is False
    with pytest.raises(ConnectionError, match="No pppp connection"):
        svc.api_command(7, value=9)
    svc._api.state = PPPPState.Connected
    result = svc.api_command(7, value=9)

    assert result == "ok"
    assert b'"commandType": 7' in sent[0][0]
    assert sent[0][2] is False
    svc._api.state = PPPPState.Connected
    assert svc.connected is True


def test_pppp_service_drains_xzyh_and_tolerates_handler_errors(monkeypatch):
    svc = object.__new__(PPPPService)
    svc._handler_lock = __import__("threading").Lock()
    captured = []
    svc.xzyh_handlers = [
        lambda item: (_ for _ in ()).throw(RuntimeError("ignore")),
        lambda item: captured.append(item),
    ]
    svc._api = SimpleNamespace(
        chans=[
            FakeFD(
                peeks=[b"XZYH" + b"\x00" * 12, b""],
                reads=[b"XZYH" + b"\x00" * 12 + b"DATA"],
            )
        ]
    )
    monkeypatch.setattr("web.service.pppp.Xzyh.parse", lambda hdr: [SimpleNamespace(len=4)])

    svc._drain_xzyh(0)

    assert len(captured) == 1
    assert captured[0][0] == 0
    assert captured[0][1].data == b"DATA"


def test_pppp_service_worker_run_handles_reset_aabb_and_xzyh(monkeypatch):
    svc = object.__new__(PPPPService)
    notifications = []
    drained = []
    svc.notify = lambda item: notifications.append(item)
    svc._drain_xzyh = lambda chan: drained.append(chan)

    svc._api = SimpleNamespace(poll=lambda timeout=0: (_ for _ in ()).throw(ConnectionResetError()))
    with pytest.raises(ServiceRestartSignal):
        svc.worker_run(timeout=0.1)

    channel = FakeFD(
        peeks=[b"\xaa\xbb\x00\x00", b"\xaa\xbb" + b"\x00" * 10, b"\xaa" * 15],
        reads=[],
    )
    svc._api = SimpleNamespace(
        poll=lambda timeout=0: SimpleNamespace(type=208, chan=0),
        chans=[channel],
    )
    monkeypatch.setattr("web.service.pppp.Aabb.parse", lambda data: [SimpleNamespace(len=1)])
    svc._recv_aabb = lambda fd: (SimpleNamespace(data=None), b"x")
    svc.worker_run(timeout=0.1)

    assert notifications[0][0] == 0
    assert notifications[0][1].data == b"x"
    # Single-channel API: the skip_rx_gap path is skipped (len(chans) == 1) and
    # the AABB packet doesn't trigger an XZYH drain (M6 - no redundant
    # unconditional drain of channel 1).
    assert drained == []

    drained.clear()
    notifications.clear()
    channel = FakeFD(peeks=[b"XZYH" + b"\x00" * 12], reads=[])
    svc._api = SimpleNamespace(
        poll=lambda timeout=0: SimpleNamespace(type=208, chan=0),
        chans=[channel],
    )
    svc.worker_run(timeout=0.1)

    # XZYH-prefixed DRW data on channel 0 drains channel 0 only.
    assert drained == [0]

    channel = FakeFD(
        peeks=[b"abcd" + b"\x00" * 12, b"abcd"],
        reads=[],
    )
    svc._drain_xzyh = PPPPService._drain_xzyh.__get__(svc, PPPPService)
    svc._api = SimpleNamespace(
        poll=lambda timeout=0: SimpleNamespace(type=208, chan=1),
        chans=[FakeFD(peeks=[], reads=[]), channel],
    )
    svc.worker_run(timeout=0.1)


def test_filetransfer_notify_upload_swallow_and_error_paths(monkeypatch):
    svc = object.__new__(FileTransferService)
    svc.PROGRESS_INTERVAL = 0.0
    notifier_events = []
    svc.notify = lambda payload: (_ for _ in ()).throw(RuntimeError("boom"))
    svc._notifier = SimpleNamespace(send=lambda *args, **kwargs: notifier_events.append((args, kwargs)))
    svc._notify_upload({"status": "x"})
    uploads = []
    svc.notify = lambda payload: uploads.append(payload)

    mqtt = SimpleNamespace(set_gcode_layer_count=lambda count: None)
    old_svc = app.svc
    old_config = app.config.get("config")
    old_printer_index = app.config.get("printer_index")
    old_pppp_dump = app.config.get("pppp_dump")
    app.svc = SimpleNamespace(borrow=lambda name, timeout=None: _borrow(mqtt))
    app.config["config"] = FakeConfigManager(_config())
    app.config["printer_index"] = 0
    app.config["pppp_dump"] = None

    fd = SimpleNamespace(read=lambda: b"G28\n", filename="cube.gcode")
    monkeypatch.setattr("web.service.filetransfer.extract_layer_count", lambda raw: None)
    monkeypatch.setattr("web.service.filetransfer.patch_gcode_time", lambda raw: raw)

    try:
        monkeypatch.setattr(
            "web.service.filetransfer.cli.pppp.pppp_open",
            lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("offline")),
        )
        with pytest.raises(ConnectionError, match="No pppp connection"):
            svc.send_file(fd, user_name="alice")

        api = SimpleNamespace(stop=lambda timeout=None: uploads.append({"status": "stopped"}) or True)
        monkeypatch.setattr("web.service.filetransfer.cli.pppp.pppp_open", lambda *args, **kwargs: api)
        monkeypatch.setattr(
            "web.service.filetransfer.cli.pppp.pppp_send_file",
            lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError("broken")),
        )
        with pytest.raises(ConnectionError, match="PPPP transfer failed"):
            svc.send_file(fd, user_name="alice", start_print=False)
    finally:
        app.svc = old_svc
        app.config["config"] = old_config
        app.config["printer_index"] = old_printer_index
        app.config["pppp_dump"] = old_pppp_dump

    assert any(item.get("status") == "error" and "offline" in item.get("error", "") for item in uploads)
    assert any(item.get("status") == "error" and "broken" in item.get("error", "") for item in uploads)
    assert {"status": "stopped"} in uploads
    assert notifier_events == []


def test_holdoff_passed_safe_when_not_reset():
    """Holdoff.passed must not crash when deadline has never been set."""
    from web.lib.service import Holdoff

    h = Holdoff()
    assert h.passed is True


def test_pppp_worker_stop_safe_without_api():
    """worker_stop must not crash when worker_start failed before assigning _api."""
    from web.service.pppp import PPPPService

    svc = PPPPService.__new__(PPPPService)
    # Simulate state after a failed worker_start (no _api attribute)
    assert not hasattr(svc, "_api")
    svc.worker_stop()  # should not raise


def test_force_close_api_sends_close_packet_when_connected():
    """_force_close_api must notify the printer with a PktClose when the api
    is Connected, so the printer releases its single PPPP session slot right
    away instead of waiting out its own keepalive/timeout. This must stay a
    best-effort, non-blocking raw UDP send (AnkerPPPPBaseApi.send()), not the
    ack-waiting send_xzyh()/send_aabb() path, so it can't reintroduce the
    freeze-hang this code used to guard against."""
    from libflagship.pppp import PktClose
    from web.service.pppp import PPPPService

    sent = []

    class FakeSock:
        def shutdown(self, how):
            pass

        def close(self):
            sent.append("sock_closed")

    fake_api = SimpleNamespace(
        state=PPPPState.Connected,
        sock=FakeSock(),
        send=lambda pkt: sent.append(pkt),
    )

    svc = PPPPService.__new__(PPPPService)
    svc._api = fake_api

    svc._force_close_api()

    assert any(isinstance(item, PktClose) for item in sent)
    assert "sock_closed" in sent
    assert not hasattr(svc, "_api")
    assert fake_api.state == PPPPState.Disconnected


def test_force_close_api_skips_close_packet_when_not_connected():
    """When the api is already Disconnected (e.g. mid freeze-recovery, the
    exact scenario the original 'never send close' comment was protecting
    against), _force_close_api must not attempt a send — sending would trip
    AnkerPPPPBaseApi.send()'s own ConnectionError guard for Idle/Disconnected
    states — and must still tear the socket down cleanly without raising."""
    from web.service.pppp import PPPPService

    sent = []

    class FakeSock:
        def shutdown(self, how):
            pass

        def close(self):
            sent.append("sock_closed")

    def _unexpected_send(pkt):
        raise AssertionError("send() must not be called when api is not Connected")

    fake_api = SimpleNamespace(
        state=PPPPState.Disconnected,
        sock=FakeSock(),
        send=_unexpected_send,
    )

    svc = PPPPService.__new__(PPPPService)
    svc._api = fake_api

    svc._force_close_api()  # should not raise

    assert "sock_closed" in sent
    assert not hasattr(svc, "_api")


def test_force_close_api_send_failure_does_not_block_socket_teardown():
    """A raised exception from api.send() (e.g. a transient socket error)
    must not prevent the unconditional socket teardown that follows — that
    teardown is the real safety net, the close-packet send is only a
    best-effort optimization."""
    from web.service.pppp import PPPPService

    sent = []

    class FakeSock:
        def shutdown(self, how):
            pass

        def close(self):
            sent.append("sock_closed")

    def _raising_send(pkt):
        raise OSError("network is unreachable")

    fake_api = SimpleNamespace(
        state=PPPPState.Connected,
        sock=FakeSock(),
        send=_raising_send,
    )

    svc = PPPPService.__new__(PPPPService)
    svc._api = fake_api

    svc._force_close_api()  # should not raise despite send() failing

    assert "sock_closed" in sent
    assert not hasattr(svc, "_api")


def test_reserve_session_waits_full_stop_timeout_before_yielding():
    """reserve_session must give the shared service enough time to actually
    stop (>= 15s wait) before the file-transfer path connects — an actively
    streaming video session can take longer than 5s to release its hold."""
    from web.service.pppp import reserve_session

    events = []
    fake_svc = SimpleNamespace(
        wanted=True,
        stop=lambda: events.append(("stop", None)),
        await_stopped=lambda timeout=None: events.append(("await_stopped", timeout)),
        start=lambda: events.append(("start", None)),
    )

    old_svc = app.svc
    app.svc = SimpleNamespace(svcs={"pppp": fake_svc})
    try:
        with reserve_session(printer_index=0):
            events.append(("yield", None))
    finally:
        app.svc = old_svc

    assert [name for name, _ in events] == ["stop", "await_stopped", "yield", "start"]
    wait_timeout = dict(events)["await_stopped"]
    assert wait_timeout is not None and wait_timeout >= 15.0


def test_pppp_reports_link_state_to_ha(monkeypatch):
    """pppp_connected is reported to the HA bridge when the link stops."""
    from types import SimpleNamespace
    import web
    from web.service.pppp import PPPPService

    updates = []
    mqtt = SimpleNamespace(_ha=SimpleNamespace(update_state=lambda **kw: updates.append(kw)))
    monkeypatch.setattr(web, "get_mqtt_service", lambda printer_index=None: mqtt)
    svc = PPPPService.__new__(PPPPService)
    svc.printer_index = 0
    svc._set_ha_pppp_connected(True)
    svc.worker_stop()
    assert updates == [{"pppp_connected": True}, {"pppp_connected": False}]


# --- T-02.5-04 (BUG-17): PPPPService.worker_start must not leak its socket ---


class _LeakSock:
    def __init__(self):
        self.closed = False

    def shutdown(self, how):
        pass

    def close(self):
        self.closed = True


class _LeakDumper:
    def __init__(self):
        self.closed = False

    def rx(self, data, addr):
        pass

    def tx(self, data, addr):
        pass

    def close(self):
        self.closed = True


def _pppp_connect_harness(monkeypatch, recv):
    import web.service.pppp as pppp_mod

    sock = _LeakSock()
    dumper = _LeakDumper()
    api = SimpleNamespace(
        sock=sock,
        state=PPPPState.Idle,
        dumper=None,
        connect_lan_search=lambda: None,
        recv=recv,
        process=lambda msg: None,
    )
    api.set_dumper = lambda d: setattr(api, "dumper", d)

    monkeypatch.setitem(app.config, "config", FakeConfigManager(_config()))
    monkeypatch.setitem(app.config, "pppp_dump", "/nonexistent/dump.txt")
    monkeypatch.setattr(pppp_mod.cli.pppp, "pppp_resolve_printer_ip", lambda *a, **k: "192.168.1.10")
    monkeypatch.setattr(pppp_mod, "Duid", SimpleNamespace(from_string=lambda s: s))
    monkeypatch.setattr(pppp_mod.AnkerPPPPAsyncApi, "open_lan", classmethod(lambda cls, duid, host: api))
    monkeypatch.setattr(pppp_mod.PacketWriter, "open", classmethod(lambda cls, filename, append=True: dumper))

    svc = object.__new__(PPPPService)
    svc.printer_index = 0
    svc.xzyh_handlers = []
    svc._handler_lock = threading.Lock()
    svc._log_repeat_state = __import__("collections").OrderedDict()
    svc._connected_event = threading.Event()
    svc._connect_failure_count = 0
    svc._connected_since = None
    return svc, sock, dumper


def test_pppp_worker_start_closes_socket_on_connection_reset(monkeypatch):
    def recv(timeout=None):
        raise ConnectionResetError("printer closed the session")

    svc, sock, dumper = _pppp_connect_harness(monkeypatch, recv)

    with pytest.raises(ServiceRestartSignal):
        svc.worker_start()

    assert sock.closed is True
    assert dumper.closed is True
    assert not hasattr(svc, "_api")


def test_pppp_worker_start_closes_socket_on_connect_timeout(monkeypatch):
    import web.service.pppp as pppp_mod

    svc, sock, dumper = _pppp_connect_harness(monkeypatch, lambda timeout=None: None)
    monkeypatch.setattr(pppp_mod, "_CONNECT_DEADLINE_SEC", 0)

    with pytest.raises(ServiceRestartSignal):
        svc.worker_start()

    assert sock.closed is True
    assert dumper.closed is True


def test_pppp_force_close_api_closes_packet_dumper():
    svc = object.__new__(PPPPService)
    sock = _LeakSock()
    dumper = _LeakDumper()
    svc._api = SimpleNamespace(state=PPPPState.Disconnected, sock=sock, dumper=dumper)

    svc._force_close_api()

    assert sock.closed is True
    assert dumper.closed is True
