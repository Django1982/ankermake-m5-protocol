"""Lock discipline of TimelapseService (no blocking work under its locks).

finish_capture()/fail_capture()/start_capture() run on the MQTT worker while
MqttQueue._state_lock is held, so they must neither join the capture thread
while holding TimelapseService._lock (the thread needs that lock) nor run the
ffmpeg assembly on the caller's thread.
"""

import os
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import web
import web.service.timelapse as timelapse_mod
from web.service.timelapse import TimelapseService, _IN_PROGRESS_SUBDIR


class FakeConfigManager:
    def __init__(self, root):
        self.config_root = root
        self._cfg = SimpleNamespace(
            printers=[SimpleNamespace(sn="SN1", name="Printer", model="V8111")],
            timelapse={"enabled": True, "interval": 5, "max_videos": 2,
                       "save_persistent": True, "light": None},
        )

    @contextmanager
    def open(self):
        yield self._cfg


def _service(tmp_path):
    svc = TimelapseService(FakeConfigManager(tmp_path), captures_dir=tmp_path)
    svc._enabled = True
    svc._interval = 0
    return svc


def _start_blocking_capture(svc, monkeypatch, current_dir):
    """Start a real capture thread that sits inside a snapshot until released,
    then touches svc._lock the way the real snapshot path does."""
    entered = threading.Event()
    release = threading.Event()
    got_lock = threading.Event()

    def fake_snapshot():
        entered.set()
        release.wait(2.0)
        svc._set_recovery_state(False)
        got_lock.set()
        svc._stop_event.wait(2.0)

    monkeypatch.setattr(svc, "_take_snapshot", fake_snapshot)
    os.makedirs(current_dir, exist_ok=True)
    svc._current_dir = current_dir
    svc._current_filename = "cube.gcode"
    svc._frame_count = 0
    svc._stop_event = threading.Event()
    svc._capture_thread = threading.Thread(target=svc._capture_loop, daemon=True)
    svc._capture_thread.start()
    assert entered.wait(2.0)
    return release, got_lock


def _assert_stop_does_not_hold_lock(svc, monkeypatch, tmp_path, call):
    monkeypatch.setattr(timelapse_mod, "_SNAPSHOT_TIMEOUT", 0.5)
    monkeypatch.setattr(TimelapseService, "_disable_video_for_timelapse", lambda self: None)
    release, got_lock = _start_blocking_capture(svc, monkeypatch, str(tmp_path / "cur"))
    stop_event = svc._stop_event
    capture_thread = svc._capture_thread

    caller = threading.Thread(target=call, daemon=True)
    caller.start()
    # The caller has asked the capture thread to stop and is now joining it.
    assert stop_event.wait(2.0)
    release.set()
    # The capture thread must be able to take svc._lock while being joined.
    assert got_lock.wait(1.5), "capture thread blocked on _lock while being joined"
    caller.join(2.0)
    assert not caller.is_alive()
    capture_thread.join(2.0)
    assert not capture_thread.is_alive()


def test_finish_capture_joins_capture_thread_outside_lock(monkeypatch, tmp_path):
    svc = _service(tmp_path)
    _assert_stop_does_not_hold_lock(
        svc, monkeypatch, tmp_path, lambda: svc.finish_capture(final=True)
    )


def test_fail_capture_joins_capture_thread_outside_lock(monkeypatch, tmp_path):
    svc = _service(tmp_path)
    _assert_stop_does_not_hold_lock(svc, monkeypatch, tmp_path, svc.fail_capture)


def test_old_capture_thread_does_not_clear_newer_thread_handle(tmp_path):
    svc = _service(tmp_path)
    newer = threading.Thread(target=lambda: None)
    svc._capture_thread = newer
    svc._stop_event.set()
    svc._capture_loop()  # an old, detached thread finishing late
    assert svc._capture_thread is newer


def test_snapshot_finishing_after_session_end_does_not_touch_next_session(monkeypatch, tmp_path):
    """A snapshot that outlives the join timeout must not count its frame
    into whatever session is current when it returns."""
    svc = _service(tmp_path)
    old_dir = str(tmp_path / "old")
    os.makedirs(old_dir, exist_ok=True)
    svc._current_dir = old_dir
    svc._current_filename = "old.gcode"
    svc._frame_count = 3
    svc._capture_camera = {"effective_source": "external"}

    def fake_capture(camera_settings, ffmpeg_path, frame_path, **kwargs):
        # The session ends and a new one starts while ffmpeg runs.
        svc._current_dir = None
        svc._current_filename = None
        svc._frame_count = 0
        with open(frame_path, "wb") as fh:
            fh.write(b"jpg")

    monkeypatch.setattr(timelapse_mod, "_resolve_ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(web.camera, "capture_camera_snapshot_to_file", fake_capture)
    svc._take_snapshot()

    assert svc._frame_count == 0
    assert not os.path.exists(os.path.join(old_dir, "frame_00003.jpg"))


def test_fail_capture_assembles_partial_video_off_the_caller_thread(monkeypatch, tmp_path):
    svc = _service(tmp_path)
    monkeypatch.setattr(TimelapseService, "_disable_video_for_timelapse", lambda self: None)
    svc._current_dir = str(tmp_path / "failed")
    os.makedirs(svc._current_dir, exist_ok=True)
    svc._current_filename = "failed.gcode"
    svc._frame_count = 2

    ran_on = []
    done = threading.Event()

    def record(self, dir_path, filename, frame_count, *, suffix=""):
        ran_on.append((threading.current_thread(), dir_path, filename, frame_count, suffix))
        done.set()

    monkeypatch.setattr(TimelapseService, "_finalize_capture_dir", record)
    svc.fail_capture()

    assert done.wait(2.0)
    thread, dir_path, filename, frame_count, suffix = ran_on[0]
    assert thread is not threading.current_thread()
    assert (dir_path, filename, frame_count, suffix) == (
        str(tmp_path / "failed"), "failed.gcode", 2, "_partial"
    )


def test_start_capture_recovers_stale_capture_off_the_caller_thread(monkeypatch, tmp_path):
    svc = _service(tmp_path)
    svc._interval = 60
    stale_dir = str(tmp_path / _IN_PROGRESS_SUBDIR / "stale")
    os.makedirs(stale_dir, exist_ok=True)
    svc._current_dir = stale_dir
    svc._current_filename = "job_a.gcode"
    svc._frame_count = 4

    ran_on = []
    done = threading.Event()

    def record(self, dir_path, filename, frame_count, *, suffix=""):
        ran_on.append((threading.current_thread(), dir_path, filename, frame_count, suffix))
        done.set()

    monkeypatch.setattr(timelapse_mod, "_resolve_ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setattr(
        TimelapseService,
        "_resolve_capture_camera",
        lambda self: {"effective_source": web.camera.CAMERA_SOURCE_PRINTER},
    )
    monkeypatch.setattr(TimelapseService, "_enable_video_for_timelapse", lambda self: None)
    monkeypatch.setattr(TimelapseService, "_take_snapshot", lambda self: None)
    monkeypatch.setattr(TimelapseService, "_finalize_capture_dir", record)
    try:
        svc.start_capture("job_b.gcode")
        assert done.wait(2.0)
    finally:
        svc._stop_capture_thread()

    thread, dir_path, filename, frame_count, suffix = ran_on[0]
    assert thread is not threading.current_thread()
    assert (dir_path, filename, frame_count, suffix) == (stale_dir, "job_a.gcode", 4, "_recovered")
