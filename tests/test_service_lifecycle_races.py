"""Service start/stop wake-up races, ServiceManager replacement, tap() and
Holdoff clock (deterministic: the service thread is parked in worker_init)."""

import threading

import pytest

import web.lib.service as service_mod
from web.lib.service import (
    Holdoff,
    RunState,
    Service,
    ServiceManager,
    ServiceStoppedError,
)


class ParkedService(Service):
    """A real Service whose thread waits in worker_init() until released."""

    def __init__(self):
        self.release = threading.Event()
        self.stop_calls = 0
        super().__init__()

    def worker_init(self):
        self.release.wait(2.0)

    def worker_stop(self):
        self.stop_calls += 1


def _finish(svc):
    svc.state = RunState.Stopped
    svc.wanted = False
    svc.running = False
    svc.release.set()
    svc.join(2.0)


def test_stop_after_start_before_thread_reacts_is_not_lost():
    svc = ParkedService()
    try:
        svc.start()
        assert svc.wanted is True and svc.state == RunState.Stopped
        svc.stop()
        assert svc.wanted is False, "stop() was dropped while start was pending"
    finally:
        _finish(svc)


def test_start_after_stop_before_thread_reacts_is_not_lost():
    svc = ParkedService()
    try:
        svc.state = RunState.Running
        svc.wanted = True
        svc.stop()
        assert svc.wanted is False
        svc.start()
        assert svc.wanted is True, "start() was dropped while stop was pending"
    finally:
        _finish(svc)


def test_shutdown_while_stopping_still_runs_worker_stop():
    svc = ParkedService()
    svc.state = RunState.Stopping
    svc.running = False
    svc.release.set()
    svc.join(2.0)
    assert not svc.is_alive()
    assert svc.stop_calls == 1


def test_holdoff_uses_a_monotonic_clock(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(service_mod.time, "monotonic", lambda: clock[0])
    holdoff = Holdoff()
    holdoff.reset(delay=5)
    assert not holdoff.passed
    clock[0] += 6  # wall clock untouched: only the monotonic clock advances
    assert holdoff.passed


def test_tap_mutates_handlers_under_the_handlers_lock():
    svc = ParkedService()
    seen = []

    class SpyList(list):
        def append(self, item):
            seen.append(("append", svc._handlers_lock.locked()))
            super().append(item)

        def remove(self, item):
            seen.append(("remove", svc._handlers_lock.locked()))
            super().remove(item)

    try:
        svc.handlers = SpyList()
        with svc.tap(lambda data: None):
            pass
        assert seen == [("append", True), ("remove", True)]
    finally:
        _finish(svc)


class FakeService:
    """Minimal managed service for ServiceManager tests."""

    def __init__(self, await_ready=None):
        self.state = RunState.Stopped
        self.wanted = False
        self.running = True
        self.stops = 0
        self._await_ready = await_ready

    def start(self):
        self.wanted = True

    def stop(self):
        self.stops += 1
        self.wanted = False

    def await_ready(self):
        if self._await_ready:
            self._await_ready()
        return True

    def await_stopped(self, timeout=None):
        return True

    def shutdown(self):
        pass


def _manager(monkeypatch):
    monkeypatch.setattr(service_mod.atexit, "register", lambda fn: None)
    return ServiceManager()


def test_get_failing_after_replacement_does_not_touch_new_service(monkeypatch):
    mgr = _manager(monkeypatch)
    entered = threading.Event()
    release = threading.Event()

    def old_await_ready():
        entered.set()
        release.wait(2.0)
        raise ServiceStoppedError("old service was replaced")

    old = FakeService(await_ready=old_await_ready)
    new = FakeService()
    mgr.register("svc", old)
    result = []

    def borrower():
        try:
            mgr.get("svc")
        except BaseException as exc:  # noqa: BLE001 - recording the outcome
            result.append(type(exc))

    t = threading.Thread(target=borrower, daemon=True)
    t.start()
    assert entered.wait(2.0)
    mgr.replace_service("svc", new)
    mgr.refs["svc"] = 1  # someone borrowed the new service meanwhile
    release.set()
    t.join(2.0)

    assert result == [ServiceStoppedError]
    assert mgr.refs["svc"] == 1
    assert new.stops == 0


def test_borrow_released_after_replacement_does_not_touch_new_service(monkeypatch):
    mgr = _manager(monkeypatch)
    old, new = FakeService(), FakeService()
    mgr.register("svc", old)
    with mgr.borrow("svc") as svc:
        assert svc is old
        mgr.replace_service("svc", new)
        mgr.refs["svc"] = 1  # someone borrowed the new service meanwhile
    assert mgr.refs["svc"] == 1
    assert new.stops == 0


def test_put_never_underflows(monkeypatch):
    mgr = _manager(monkeypatch)
    mgr.register("svc", FakeService())
    mgr.put("svc")
    assert mgr.refs["svc"] == 0
