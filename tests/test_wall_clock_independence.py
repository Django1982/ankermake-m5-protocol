"""Intervals and deadlines must not depend on the wall clock (BUG-20).

An RTC-less Raspberry Pi steps its wall clock by hours at boot when NTP
syncs. Every timeout, retry interval and stability window must therefore be
measured with time.monotonic(); these tests replace the modules' ``datetime``
with one that refuses to be read, so any wall-clock arithmetic fails loudly.
"""

import sqlite3
import time
from types import SimpleNamespace

import pytest


class _NoWallClock:
    @staticmethod
    def now(*args, **kwargs):
        raise AssertionError("wall clock read for an interval or deadline")


def test_holdoff_uses_monotonic_clock(monkeypatch):
    import web.lib.service as service

    monkeypatch.setattr(service, "datetime", _NoWallClock, raising=False)
    holdoff = service.Holdoff()

    holdoff.reset(delay=60)
    assert holdoff.passed is False
    holdoff.reset(delay=-1)
    assert holdoff.passed is True


def test_channel_schedules_and_retransmits_without_wall_clock(monkeypatch):
    import libflagship.ppppapi as ppppapi

    monkeypatch.setattr(ppppapi, "datetime", _NoWallClock, raising=False)
    chan = ppppapi.Channel(index=0)
    chan.timeout = 0.01

    chan.write(b"x" * 10, block=False)
    first = chan.poll()
    time.sleep(0.03)
    again = chan.poll()

    assert len(first) == 1
    assert len(again) >= 1  # retransmit interval elapsed: sent again

    with pytest.raises(TimeoutError):
        ppppapi.Channel(index=1).write(b"y", block=True, timeout=0.05)


def _mqtt_client(loop):
    from libflagship.mqttapi import AnkerMQTTBaseClient

    fake = SimpleNamespace(loop=loop)
    return AnkerMQTTBaseClient("SN1", fake, b"k" * 16)


def test_mqtt_waits_use_monotonic_clock(monkeypatch):
    import libflagship.mqttapi as mqttapi

    monkeypatch.setattr(mqttapi, "datetime", _NoWallClock, raising=False)
    client = _mqtt_client(lambda timeout=None: time.sleep(0.001))

    assert client.await_response(1000, timeout=0.05) is None
    assert client.await_responses(1000, timeout=0.05, collect_window=0.01) == []

    client._mqtt.connect = lambda server, port, timeout: None
    with pytest.raises(IOError):
        client.connect("broker.invalid", timeout=0.05)


def test_pppp_service_stability_window_uses_monotonic_clock(monkeypatch):
    import web.service.pppp as pppp_mod

    monkeypatch.setattr(pppp_mod, "datetime", _NoWallClock, raising=False)
    svc = object.__new__(pppp_mod.PPPPService)
    svc._connect_failure_count = 3
    svc._connected_since = time.monotonic() - pppp_mod._STABLE_CONNECTION_SEC - 1

    svc._note_connection_lost()

    assert svc._connect_failure_count == 0


def test_history_duration_is_never_negative_after_a_backward_clock_step(tmp_path):
    from web.service.history import PrintHistory

    history = PrintHistory(db_path=str(tmp_path / "history.db"))
    history.record_start("cube.gcode", task_id="t1")
    with history._lock, history._connect() as conn:
        # Started "in the future": the wall clock stepped back after start.
        conn.execute("UPDATE print_history SET started_at='2999-01-01T00:00:00'")
    history.record_finish("cube.gcode", task_id="t1")

    row = (
        sqlite3.connect(str(tmp_path / "history.db"))
        .execute("SELECT duration_sec, status FROM print_history")
        .fetchone()
    )
    assert row == (0, "finished")


def test_history_tolerates_offset_aware_started_at(tmp_path):
    from web.service.history import PrintHistory

    history = PrintHistory(db_path=str(tmp_path / "history.db"))
    history.record_start("cube.gcode", task_id="t1")
    with history._lock, history._connect() as conn:
        conn.execute("UPDATE print_history SET started_at='2020-01-01T00:00:00Z'")
    history.record_fail("cube.gcode", reason="test", task_id="t1")

    row = (
        sqlite3.connect(str(tmp_path / "history.db"))
        .execute("SELECT duration_sec, status FROM print_history")
        .fetchone()
    )
    assert row[1] == "failed"
    assert row[0] > 0
