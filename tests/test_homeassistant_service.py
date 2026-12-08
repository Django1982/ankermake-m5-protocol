import json
import threading
from contextlib import contextmanager
from types import SimpleNamespace

import web as web_module
from web.service.homeassistant import HomeAssistantService


class FakeConfigManager:
    def __init__(self, cfg):
        self.cfg = cfg

    @contextmanager
    def open(self):
        yield self.cfg


class FakeMQTTClient:
    def __init__(self):
        self.published = []
        self.subscriptions = []
        self.username_password = None
        self.connected = None
        self.loop_started = False
        self.loop_stopped = False
        self.disconnected = False
        self.will = None
        self.reconnect_delay = None

    def username_pw_set(self, user, password):
        self.username_password = (user, password)

    def will_set(self, topic, payload=None, qos=0, retain=False):
        self.will = (topic, payload, qos, retain)

    def connect(self, host, port, keepalive=60):
        self.connected = (host, port, keepalive)

    def connect_async(self, host, port, keepalive=60):
        self.connected = (host, port, keepalive)

    def reconnect_delay_set(self, min_delay=1, max_delay=120):
        self.reconnect_delay = (min_delay, max_delay)

    def loop_start(self):
        self.loop_started = True

    def loop_stop(self):
        self.loop_stopped = True

    def disconnect(self):
        self.disconnected = True

    def publish(self, topic, payload, qos=0, retain=False):
        self.published.append((topic, payload, qos, retain))

    def subscribe(self, topic, qos=0):
        self.subscriptions.append((topic, qos))


def _service_config(enabled=True):
    return SimpleNamespace(
        home_assistant={
            "enabled": enabled,
            "mqtt_host": "mqtt.example",
            "mqtt_port": 1884,
            "mqtt_username": "ha-user",
            "mqtt_password": "ha-pass",
            "discovery_prefix": "ha",
        }
    )


def test_homeassistant_reload_and_state_publish():
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    client = FakeMQTTClient()
    svc._client = client
    svc._connected = True

    svc.update_state(nozzle_temp=210, print_status="printing")
    svc.update_state(nozzle_temp=210, print_status="printing")

    assert svc.enabled is True
    assert svc._host == "mqtt.example"
    assert svc._port == 1884
    assert len(client.published) == 1
    topic, payload, _qos, retain = client.published[0]
    assert topic == "ankerctl/SN123/state"
    assert retain is True
    decoded = json.loads(payload)
    assert decoded["nozzle_temp"] == 210
    assert decoded["print_status"] == "printing"


def test_homeassistant_publish_discovery_emits_expected_entities():
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    client = FakeMQTTClient()
    svc._client = client
    svc._connected = True

    svc._publish_discovery()

    topics = [topic for topic, *_ in client.published]
    assert "ha/sensor/ankerctl_SN123/print_progress/config" in topics
    assert "ha/sensor/ankerctl_SN123/fan_speed/config" in topics
    assert "ha/binary_sensor/ankerctl_SN123/mqtt_connected/config" in topics
    assert "ha/switch/ankerctl_SN123/light/config" in topics
    assert "ha/camera/ankerctl_SN123/camera/config" in topics
    assert len(client.published) == 16


def test_homeassistant_ha_web_urls_use_the_camera_token_not_the_api_key(monkeypatch):
    """The URLs are stored in Home Assistant, so they carry the camera-only token (SEC-08)."""
    svc = HomeAssistantService(
        FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer", printer_index=0
    )
    monkeypatch.delenv("ANKERCTL_API_KEY", raising=False)
    monkeypatch.setitem(web_module.app.config, "api_key", "resolved-key")
    monkeypatch.setitem(web_module.app.config, "camera_token", "cam-token")

    mjpeg_url, snapshot_url = svc._ha_web_urls()

    for url in (mjpeg_url, snapshot_url):
        assert "camera_token=cam-token" in url
        assert "resolved-key" not in url and "apikey=" not in url


def test_homeassistant_on_connect_and_light_command(monkeypatch):
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    client = FakeMQTTClient()
    light_calls = []
    old_svc = web_module.app.svc
    web_module.app.svc = SimpleNamespace(
        svcs={"videoqueue": SimpleNamespace(api_light_state=lambda state: light_calls.append(state))}
    )

    class FakeThread:
        def __init__(self, target=None, args=None, daemon=None, name=None):
            self.target = target
            self.args = args or ()
            self.daemon = daemon
            self.name = name
            self.started = False

        def start(self):
            self.started = True

        def is_alive(self):
            return False

        def join(self, timeout=None):
            return None

    monkeypatch.setattr("web.service.homeassistant.threading.Thread", FakeThread)

    try:
        svc._client = client
        svc._on_connect(client, None, None, 0)
        svc._handle_light_command("ON")
    finally:
        web_module.app.svc = old_svc

    assert svc._connected is True
    assert ("ankerctl/SN123/light/set", 1) in client.subscriptions
    assert light_calls == [True]
    assert svc._state["light"] is True


def test_homeassistant_start_and_stop(monkeypatch):
    fake_client = FakeMQTTClient()

    class FakePahoModule:
        class CallbackAPIVersion:
            VERSION1 = object()

        @staticmethod
        def Client(*args, **kwargs):
            return fake_client

    monkeypatch.setattr("web.service.homeassistant.paho_mqtt", FakePahoModule)

    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    svc.start()
    svc._connected = True
    svc.stop()

    assert fake_client.username_password == ("ha-user", "ha-pass")
    assert fake_client.connected == ("mqtt.example", 1884, 60)
    assert fake_client.reconnect_delay == (1, 60)
    assert fake_client.loop_started is True
    assert fake_client.disconnected is True
    assert fake_client.loop_stopped is True


def test_homeassistant_start_survives_unreachable_broker(monkeypatch):
    """connect_async stores params without doing I/O, so a broker that is
    unreachable at startup should still leave the client active — paho's
    background thread will retry."""
    fake_client = FakeMQTTClient()

    class FakePahoModule:
        class CallbackAPIVersion:
            VERSION1 = object()

        @staticmethod
        def Client(*args, **kwargs):
            return fake_client

    monkeypatch.setattr("web.service.homeassistant.paho_mqtt", FakePahoModule)

    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    svc.start()

    # Broker is unreachable, so we are not connected yet — but the client
    # is alive and loop_start has been called, so paho will keep retrying.
    assert svc._client is fake_client
    assert svc._connected is False
    assert fake_client.loop_started is True
    assert fake_client.reconnect_delay == (1, 60)


def test_homeassistant_start_handles_invalid_broker_config(monkeypatch):
    """connect_async raises ValueError for bad host/port — that's a
    genuine misconfiguration, not transient unreachability, so we give up
    cleanly rather than leaving paho's thread running."""
    fake_client = FakeMQTTClient()

    def bad_connect_async(host, port, keepalive=60):
        raise ValueError(f"invalid port: {port}")

    fake_client.connect_async = bad_connect_async

    class FakePahoModule:
        class CallbackAPIVersion:
            VERSION1 = object()

        @staticmethod
        def Client(*args, **kwargs):
            return fake_client

    monkeypatch.setattr("web.service.homeassistant.paho_mqtt", FakePahoModule)

    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    svc.start()

    assert svc._client is None
    # loop_start must NOT have been called when connect_async failed
    assert fake_client.loop_started is False


def test_homeassistant_reload_restarts_on_config_change(monkeypatch):
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    svc._client = FakeMQTTClient()
    calls = []
    monkeypatch.setattr(svc, "stop", lambda: calls.append("stop"))
    monkeypatch.setattr(svc, "start", lambda: calls.append("start"))

    changed = SimpleNamespace(
        home_assistant={
            "enabled": True,
            "mqtt_host": "other.example",
            "mqtt_port": 1884,
            "mqtt_username": "ha-user",
            "mqtt_password": "ha-pass",
            "discovery_prefix": "ha",
        }
    )

    svc.reload_config(changed)

    assert calls == ["stop", "start"]
    assert svc._host == "other.example"


def test_homeassistant_disconnect_and_publish_failures_are_non_fatal():
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    svc._client = SimpleNamespace(publish=lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError("boom")))
    svc._connected = True

    svc._publish("topic/test", "payload", retain=True)
    svc._on_disconnect(None, None, 1)

    assert svc._connected is False


def test_homeassistant_reload_config_survives_bad_port_type():
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    prior_port = svc._port

    bad_config = SimpleNamespace(
        home_assistant={
            "enabled": True,
            "mqtt_host": "mqtt.example",
            "mqtt_port": "not-a-number",
            "mqtt_username": "ha-user",
            "mqtt_password": "ha-pass",
            "discovery_prefix": "ha",
        }
    )

    svc.reload_config(bad_config)

    assert svc._port == prior_port


def test_register_mjpeg_camera_idempotency_matches_own_entry(monkeypatch):
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    svc._ha_base_url = "http://ha.example"
    svc._ha_token = "token"

    camera_name = f"AnkerMake {svc._printer_sn}"
    existing_entries = [{"domain": "mjpeg", "title": camera_name, "entry_id": "existing-entry-id"}]

    calls = []

    def fake_request(method, path, body=None, ha_base_url=None, ha_token=None):
        calls.append((method, path))
        if method == "GET":
            return existing_entries
        raise AssertionError("should not attempt to create a duplicate camera entry")

    monkeypatch.setattr(svc, "_ha_rest_request", fake_request)

    svc._register_ha_mjpeg_camera()

    assert svc._ha_mjpeg_entry_id == "existing-entry-id"
    assert calls == [("GET", "/api/config/config_entries")]


def test_start_and_stop_hold_lock(monkeypatch):
    """start() holds self._lock while it creates the client, so two
    near-simultaneous reload_config() calls can't race on self._client.
    stop() only swaps the client out under the lock; the blocking teardown
    (REST DELETE, paho loop_stop) runs outside it, because paho callbacks
    take the same lock on the network thread being joined."""
    fake_client = FakeMQTTClient()
    svc_holder = []
    lock_states_on_connect = []

    class FakePahoModule:
        class CallbackAPIVersion:
            VERSION1 = object()

        @staticmethod
        def Client(*args, **kwargs):
            lock_states_on_connect.append(svc_holder[0]._lock.locked())
            return fake_client

    monkeypatch.setattr("web.service.homeassistant.paho_mqtt", FakePahoModule)

    # Construct with enabled=False so __init__ -> reload_config() does not
    # auto-start before svc_holder is populated for the FakePahoModule closure.
    svc = HomeAssistantService(
        FakeConfigManager(_service_config(enabled=False)), printer_sn="SN123", printer_name="Printer"
    )
    svc_holder.append(svc)
    svc._enabled = True
    svc.start()

    assert lock_states_on_connect == [True]

    lock_states_on_unregister = []
    orig_unregister = svc._unregister_ha_mjpeg_camera

    def spy_unregister():
        lock_states_on_unregister.append(svc._lock.locked())
        return orig_unregister()

    svc._unregister_ha_mjpeg_camera = spy_unregister
    svc.stop()

    assert lock_states_on_unregister == [False]


def test_rapid_reconnect_no_thread_leak():
    """Rapid _on_connect calls should not accumulate availability threads.
    The generation counter ensures stale threads self-terminate."""
    import threading
    import time

    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    svc._enabled = True
    svc._connected = True
    svc._client = SimpleNamespace(
        subscribe=lambda *a, **kw: None,
        publish=lambda *a, **kw: None,
    )
    svc._publish_discovery = lambda: None

    for _ in range(5):
        svc._on_connect(svc._client, None, None, 0)

    assert svc._availability_generation == 5
    time.sleep(0.2)
    alive = [t for t in threading.enumerate() if t.name == "ha-mqtt-avail"]
    assert len(alive) <= 1, f"Expected <=1 availability threads, found {len(alive)}"

    svc._stop_event.set()
    if svc._availability_thread:
        svc._availability_thread.join(timeout=2)


def test_update_state_before_connect_is_cached_and_published_on_connect(monkeypatch):
    """An update made while the broker link is still coming up (connect_async)
    must not be dropped: it is cached and published once connected."""
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    monkeypatch.setattr(svc, "_register_ha_mjpeg_camera", lambda: None)
    monkeypatch.setattr(
        "web.service.homeassistant.threading.Thread",
        lambda *a, **k: SimpleNamespace(start=lambda: None, is_alive=lambda: False, join=lambda timeout=None: None),
    )
    client = FakeMQTTClient()
    svc._client = client
    svc._connected = False

    svc.update_state(mqtt_connected=True)
    assert svc._state["mqtt_connected"] is True
    assert not any(t.endswith("/state") for t, *_ in client.published)

    svc._on_connect(client, None, None, 0)

    states = [json.loads(p) for t, p, *_ in client.published if t.endswith("/state")]
    assert states and states[-1]["mqtt_connected"] is True


def test_stop_does_not_hold_lock_while_joining_paho_thread(monkeypatch):
    """stop() must not hold _lock while loop_stop() joins paho's network
    thread: callbacks on that thread (_on_connect, light commands) take _lock,
    so joining under it would deadlock."""
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    monkeypatch.setattr(svc, "_unregister_ha_mjpeg_camera", lambda: None)
    lock_free_during_join = []

    def loop_stop():
        acquired = svc._lock.acquire(blocking=False)
        lock_free_during_join.append(acquired)
        if acquired:
            svc._lock.release()

    client = FakeMQTTClient()
    client.loop_stop = loop_stop
    svc._client = client
    svc._connected = True

    svc.stop()

    assert lock_free_during_join == [True]


def test_on_connect_replays_state_without_taking_lock(monkeypatch):
    """The state replay in _on_connect() uses _state_publish_lock, not _lock."""
    real_thread = threading.Thread
    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    monkeypatch.setattr(svc, "_register_ha_mjpeg_camera", lambda: None)
    monkeypatch.setattr(
        "web.service.homeassistant.threading.Thread",
        lambda *a, **k: SimpleNamespace(start=lambda: None, is_alive=lambda: False, join=lambda timeout=None: None),
    )
    client = FakeMQTTClient()
    svc._client = client
    svc._state["mqtt_connected"] = True

    done = threading.Event()
    worker = real_thread(target=lambda: (svc._publish_state(), done.set()))
    with svc._lock:
        worker.start()
        assert done.wait(2.0), "_publish_state() blocked on _lock"
    worker.join(2.0)


def test_connect_replay_cannot_overwrite_newer_state(monkeypatch):
    """The on-connect replay (paho thread) and a concurrent update_state() must not
    leave an older snapshot as the last retained state (from ronschaeffer b9bc109)."""
    import threading
    import time as _time

    import web.service.homeassistant as ha_module

    svc = HomeAssistantService(FakeConfigManager(_service_config()), printer_sn="SN123", printer_name="Printer")
    client = FakeMQTTClient()
    svc._client = client
    svc._connected = True
    svc._state["mqtt_connected"] = False

    real_dumps = ha_module.json.dumps
    worker = {}

    def slow_first_dumps(obj, *args, **kwargs):
        out = real_dumps(obj, *args, **kwargs)
        if "t" not in worker:
            # Replay has snapshotted the old state; a worker updates meanwhile.
            worker["t"] = threading.Thread(target=lambda: svc.update_state(mqtt_connected=True))
            worker["t"].start()
            _time.sleep(0.2)
        return out

    monkeypatch.setattr(ha_module.json, "dumps", slow_first_dumps)
    svc._publish_state()  # the replay
    worker["t"].join(timeout=5)

    states = [json.loads(p) for t, p, *_ in client.published if t == "ankerctl/SN123/state"]
    assert states[-1]["mqtt_connected"] is True


def test_device_info_reports_the_printer_model():
    """FEAT-08: the HA device registry said "M5" for every printer."""
    m5 = HomeAssistantService(FakeConfigManager(_service_config(enabled=False)), printer_sn="SN1")
    m5c = HomeAssistantService(
        FakeConfigManager(_service_config(enabled=False)), printer_sn="SN2", printer_model="V8110"
    )
    assert m5._device_info()["model"] == "M5"
    assert m5c._device_info()["model"] == "M5C"


def test_printer_model_names():
    import cli.model

    assert cli.model.printer_model_name("V8111") == "M5"
    assert cli.model.printer_model_name("V8110") == "M5C"
    assert cli.model.printer_model_name("V9999") == "V9999"
    assert cli.model.printer_model_name(None) == "M5"
