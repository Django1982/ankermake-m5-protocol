"""MQTT disconnect detection, guarded payload parsing and MqttQueue teardown."""

import queue
import threading
import time
from types import SimpleNamespace

import paho.mqtt.client as paho
import pytest

import libflagship.mqttapi as mqttapi
from libflagship.mqttapi import AnkerMQTTBaseClient
from web.lib.service import ServiceRestartSignal
from web.service.mqtt import MqttQueue


class FakePaho:
    def __init__(self, rc=paho.MQTT_ERR_SUCCESS, on_loop=None):
        self.rc = rc
        self.loops = 0
        self.on_loop = on_loop

    def connect(self, host, port, keepalive):
        pass

    def loop(self, timeout=1.0):
        self.loops += 1
        if self.on_loop:
            self.on_loop()
        return self.rc


def _client(rc=paho.MQTT_ERR_SUCCESS, on_loop=None):
    return AnkerMQTTBaseClient("SN", FakePaho(rc, on_loop), b"0" * 16)


def test_fetch_raises_when_the_connection_is_lost():
    client = _client(rc=paho.MQTT_ERR_CONN_LOST)
    with pytest.raises(ConnectionResetError):
        client.fetch(timeout=0.01)


def test_fetch_returns_messages_while_connected():
    client = _client()
    client._queue.append(("msg", [{"commandType": 1}]))
    assert client.fetch(timeout=0.01) == [("msg", [{"commandType": 1}])]


def test_connect_fails_fast_on_loop_error():
    client = _client(rc=paho.MQTT_ERR_NO_CONN)
    with pytest.raises(ConnectionError):
        client.connect("broker.invalid", timeout=60)
    assert client._mqtt.loops == 1


def test_on_message_ignores_payload_that_is_not_json(monkeypatch):
    client = _client()
    monkeypatch.setattr(
        mqttapi.MqttMsg, "parse", classmethod(lambda cls, payload, key: (SimpleNamespace(data=b"not json"), b""))
    )
    client._on_message(None, None, SimpleNamespace(payload=b"\x00"))
    assert client._queue == []


def test_await_response_skips_objects_that_are_not_dicts():
    client = _client()
    client._queue.append(("msg", ["text", 5, {"no": "type"}, {"commandType": 1001, "ok": True}]))
    assert client.await_response(1001, timeout=0.5) == {"commandType": 1001, "ok": True}


def test_await_responses_skips_objects_that_are_not_dicts():
    client = _client()
    client._queue.append(("msg", [None, {"commandType": 1001, "n": 1}]))
    assert client.await_responses(1001, timeout=0.5, collect_window=0.0) == [{"commandType": 1001, "n": 1}]


def _mqtt_queue():
    q = object.__new__(MqttQueue)
    q.printer_index = 0
    now = time.time()
    q._last_message_time = now
    q._connection_started_at = now
    q._last_query = now
    q._silent_reconnect_count = 0
    return q


def test_worker_run_restarts_promptly_when_the_broker_drops():
    q = _mqtt_queue()

    def fetch(timeout):
        raise ConnectionResetError("MQTT connection lost (rc=7)")

    q.client = SimpleNamespace(fetch=fetch)
    with pytest.raises(ServiceRestartSignal):
        q.worker_run(timeout=0.01)


def test_notification_worker_cleans_up_and_exits_on_sentinel():
    q = _mqtt_queue()
    q._notification_queue = queue.Queue()
    cleaned = []

    def send(event, payload=None, attachments=None):
        raise RuntimeError("apprise down")

    q._notifier = SimpleNamespace(
        is_event_enabled=lambda event: True,
        build_attachments=lambda preview_url=None: (["a"], ["/tmp/x"]),
        send=send,
        cleanup_attachments=lambda paths: cleaned.append(paths),
    )
    q._notification_queue.put(("evt", {}, True, None))
    q._notification_queue.put(None)
    t = threading.Thread(target=q._notification_worker, daemon=True)
    t.start()
    t.join(2.0)
    assert not t.is_alive(), "notification worker must exit on the sentinel"
    assert cleaned == [["/tmp/x"]]


def test_thread_exit_releases_worker_resources(monkeypatch):
    q = _mqtt_queue()
    closed = []
    q._notification_queue = queue.Queue()
    q._notification_thread = SimpleNamespace(is_alive=lambda: False)
    q._history = SimpleNamespace(close=lambda: closed.append("history"))
    q._timelapse = SimpleNamespace(shutdown=lambda: closed.append("timelapse"))
    monkeypatch.setattr("web.lib.service.Service.run", lambda self: None)

    MqttQueue.run(q)

    assert closed == ["timelapse", "history"]
    assert q._notification_queue.get_nowait() is None
