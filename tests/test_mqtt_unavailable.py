"""Requests that need MQTT must not hang when the MQTT service cannot start (issue #133)."""

import io
import threading
import time
from contextlib import contextmanager
from datetime import datetime

import pytest

import web
from cli.model import Account, Config, Printer
from web import app
from web.lib.service import RunState, Service, ServiceManager, ServiceUnavailableError

API_KEY = "test-key-133"


class FakeConfigManager:
    def __init__(self, cfg):
        self.cfg = cfg

    @contextmanager
    def open(self):
        yield self.cfg

    @contextmanager
    def modify(self):
        yield self.cfg


def _config():
    printer = Printer(
        id="SN1",
        sn="SN1",
        name="Printer",
        model="V8111",
        create_time=datetime(2024, 1, 1, 12, 0, 0),
        update_time=datetime(2024, 1, 1, 12, 0, 0),
        wifi_mac="aabbccddeeff",
        ip_addr="192.168.1.10",
        mqtt_key=b"\x01\x02",
        api_hosts=["api.example"],
        p2p_hosts=["p2p.example"],
        p2p_duid="duid-SN1",
        p2p_key="secret",
    )
    account = Account(auth_token="token", region="eu", user_id="user-1", email="user@example.com")
    return Config(account=account, printers=[printer])


def _install(monkeypatch, services):
    monkeypatch.setattr(app, "svc", services)
    for key, value in {
        "api_key": API_KEY,
        "printer_index": 0,
        "login": True,
        "config": FakeConfigManager(_config()),
        "video_supported": True,
        "unsupported_device": False,
    }.items():
        monkeypatch.setitem(app.config, key, value)


class NeverReadyService(Service):
    """A service whose start always fails, like MQTT with the broker unreachable."""

    def worker_init(self):
        self.starts = 0

    def worker_start(self):
        self.starts += 1
        raise ConnectionRefusedError("[Errno 111] Connection refused")

    def worker_run(self, timeout):
        time.sleep(timeout)

    def worker_stop(self):
        pass


@pytest.fixture
def never_ready():
    svc = NeverReadyService()
    yield svc
    if svc.is_alive():  # parked services have no thread left to stop
        svc.stop()
        svc.await_stopped(timeout=2)
        svc.shutdown()


# --- web.lib.service -------------------------------------------------------------------------


def test_await_ready_with_timeout_raises_instead_of_waiting_forever(never_ready):
    never_ready.start()
    started = time.monotonic()
    with pytest.raises(ServiceUnavailableError):
        never_ready.await_ready(timeout=0.5)
    assert time.monotonic() - started < 2.0


def test_await_ready_without_timeout_keeps_waiting(never_ready):
    """Background callers keep today's behaviour: no deadline unless one is asked for."""
    never_ready.start()
    outcome = []

    def wait():
        try:
            outcome.append(never_ready.await_ready())
        except Exception as exc:  # the fixture stops the service at teardown
            outcome.append(exc)

    t = threading.Thread(target=wait, daemon=True)
    t.start()
    t.join(1.0)
    assert t.is_alive() and not outcome


def test_manager_get_with_timeout_releases_its_reference(never_ready):
    mgr = ServiceManager()
    mgr.register("mqttqueue", never_ready)
    with pytest.raises(ServiceUnavailableError), mgr.borrow("mqttqueue", timeout=0.3):
        pytest.fail("must not yield a service that never became ready")
    assert mgr.refs["mqttqueue"] == 0


def _park(service):
    """End the service's own thread so that only the test drives start attempts."""
    service.running = False
    service.wake()
    service.join(5)
    assert not service.is_alive()


def test_start_failures_back_off_up_to_a_cap(never_ready, monkeypatch):
    _park(never_ready)
    delays = []
    original = never_ready._holdoff.reset

    def record(delay=None):
        delays.append(delay)
        original(delay=delay)

    monkeypatch.setattr(never_ready._holdoff, "reset", record)
    for _ in range(8):
        never_ready.wanted = True
        never_ready._attempt_start()
    assert delays[:5] == [1, 2, 4, 8, 15]
    assert max(delays) == 15


def test_start_back_off_resets_after_a_successful_start(never_ready, monkeypatch):
    _park(never_ready)
    delays = []
    monkeypatch.setattr(never_ready._holdoff, "reset", lambda delay=None: delays.append(delay))
    never_ready.wanted = True
    never_ready._attempt_start()
    never_ready._attempt_start()
    monkeypatch.setattr(never_ready, "worker_start", lambda: None)
    never_ready._attempt_start()
    monkeypatch.setattr(never_ready, "worker_start", NeverReadyService.worker_start.__get__(never_ready))
    never_ready._attempt_start()
    assert delays == [1, 2, 1]


def test_explicit_exception_delay_still_wins(never_ready, monkeypatch):
    _park(never_ready)

    class Slow(Exception):
        delay = 7

    def fail():
        raise Slow("try later")

    delays = []
    monkeypatch.setattr(never_ready, "worker_start", fail)
    monkeypatch.setattr(never_ready._holdoff, "reset", lambda delay=None: delays.append(delay))
    never_ready.wanted = True
    never_ready._attempt_start()
    never_ready._attempt_start()
    assert delays == [7, 7]


# --- web requests -----------------------------------------------------------------------------


class UnavailableServices:
    """Stands in for app.svc while MQTT cannot start; records what each borrow asked for."""

    def __init__(self, filetransfer=None):
        self.calls = []
        self.filetransfer = filetransfer
        self.svcs = {"mqttqueue": object(), "mqttqueue:0": object()}

    @contextmanager
    def borrow(self, name, timeout=None):
        self.calls.append((name, timeout))
        if name.startswith("mqttqueue"):
            if timeout is None:
                raise AssertionError("a web request borrowed MQTT without a deadline (would hang)")
            raise ServiceUnavailableError(f"{name}: not ready after {timeout}s")
        if name == "filetransfer" and self.filetransfer is not None:
            yield self.filetransfer
            return
        raise KeyError(name)


@pytest.fixture
def unavailable(monkeypatch):
    services = UnavailableServices()
    _install(monkeypatch, services)
    return services


def test_status_request_answers_503_instead_of_hanging(unavailable):
    client = app.test_client()
    started = time.monotonic()
    resp = client.get("/api/printer/runtime-state", headers={"X-Api-Key": API_KEY})
    assert time.monotonic() - started < 2.0
    assert resp.status_code == 503
    assert "MQTT" in resp.get_json()["error"]
    assert all(timeout == web.MQTT_REQUEST_WAIT_SEC for name, timeout in unavailable.calls if name.startswith("mqtt"))


def test_home_command_answers_503_instead_of_hanging(unavailable):
    client = app.test_client()
    resp = client.post("/api/printer/home", json={"axis": "xy"}, headers={"X-Api-Key": API_KEY})
    assert resp.status_code == 503


def test_upload_with_print_refuses_clearly_and_sends_nothing(monkeypatch):
    sent = []

    class FileTransfer:
        def send_file(self, *args, **kwargs):
            sent.append(kwargs)

    _install(monkeypatch, UnavailableServices(filetransfer=FileTransfer()))
    client = app.test_client()
    resp = client.post(
        "/api/files/local",
        data={"file": (io.BytesIO(b"G28\n"), "cube.gcode"), "print": "true"},
        headers={"X-Api-Key": API_KEY},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 503
    body = resp.get_data(as_text=True)
    assert "not started" in body and "printer" in body
    assert sent == []


def test_upload_without_print_still_works_while_mqtt_is_down(monkeypatch):
    sent = []

    class FileTransfer:
        def send_file(self, *args, **kwargs):
            sent.append(kwargs)

    _install(monkeypatch, UnavailableServices(filetransfer=FileTransfer()))
    client = app.test_client()
    resp = client.post(
        "/api/files/local",
        data={"file": (io.BytesIO(b"G28\n"), "cube.gcode"), "print": "false"},
        headers={"X-Api-Key": API_KEY},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200
    assert len(sent) == 1 and sent[0]["start_print"] is False


def test_background_borrow_keeps_waiting_semantics(monkeypatch):
    """Outside a request, borrow_mqtt passes no deadline, exactly as before."""
    seen = []

    class Recording:
        def __init__(self):
            self.svcs = {"mqttqueue": object()}

        @contextmanager
        def borrow(self, name, timeout=None):
            seen.append(timeout)
            yield None

    monkeypatch.setattr(app, "svc", Recording())
    with web.borrow_mqtt(0):
        pass
    assert seen and all(t is None for t in seen)


def test_running_state_unaffected(never_ready):
    """A ready service is returned immediately, with or without a deadline."""
    mgr = ServiceManager()
    mgr.register("mqttqueue", never_ready)
    never_ready.worker_start = lambda: None
    with mgr.borrow("mqttqueue", timeout=2.0) as svc:
        assert svc is never_ready and svc.state == RunState.Running
