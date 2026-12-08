"""HomeAssistantService lock ordering and connect-time behaviour.

paho callbacks (_on_message -> _handle_light_command) take self._lock on
paho's network thread, so stop() must not hold that lock while it joins the
network thread (loop_stop) or does blocking HTTP. _on_connect() runs on the
network thread too and must not block it on REST calls.
"""

import json
import threading
from types import SimpleNamespace

from web.service.homeassistant import HomeAssistantService

from test_homeassistant_service import FakeConfigManager, FakeMQTTClient, _service_config


def _service():
    svc = HomeAssistantService(
        FakeConfigManager(_service_config(enabled=False)), printer_sn="SN123", printer_name="Printer"
    )
    svc._enabled = True
    return svc


def test_stop_does_not_hold_lock_across_blocking_teardown():
    svc = _service()
    seen = {}

    class Client(FakeMQTTClient):
        def loop_stop(self):
            seen["loop_stop"] = svc._lock.locked()
            super().loop_stop()

        def disconnect(self):
            seen["disconnect"] = svc._lock.locked()
            super().disconnect()

    client = Client()
    svc._client = client
    svc._connected = True
    svc._unregister_ha_mjpeg_camera = lambda: seen.setdefault("unregister", svc._lock.locked())

    svc.stop()

    assert seen == {"loop_stop": False, "disconnect": False, "unregister": False}
    assert client.loop_stopped and client.disconnected
    assert (svc._availability_topic(), "offline") in [(t, p) for t, p, _, _ in client.published]
    assert svc._client is None
    assert svc._connected is False


def test_light_command_during_stop_does_not_deadlock():
    """A light command arriving on paho's thread while stop() joins it."""
    svc = _service()
    done = threading.Event()

    class Client(FakeMQTTClient):
        def loop_stop(self):
            # Simulate paho's network thread delivering a light command that
            # needs svc._lock before loop_stop() can return.
            t = threading.Thread(target=svc._handle_light_command, args=("OFF",), daemon=True)
            t.start()
            t.join(2.0)
            if not t.is_alive():
                done.set()
            super().loop_stop()

    import web

    old = web.set_printer_light_state
    web.set_printer_light_state = lambda on, idx=None: True
    try:
        svc._client = Client()
        svc._connected = True
        svc._unregister_ha_mjpeg_camera = lambda: None
        svc.stop()
    finally:
        web.set_printer_light_state = old
    assert done.is_set(), "light command blocked on _lock held by stop()"


def test_state_updated_before_connect_is_published_on_connect(monkeypatch):
    svc = _service()
    svc._register_ha_mjpeg_camera = lambda: None
    svc.update_state(mqtt_connected=True, print_status="printing")
    assert svc._state["mqtt_connected"] is True

    client = FakeMQTTClient()
    svc._client = client
    svc._on_connect(client, None, None, 0)
    try:
        states = [json.loads(p) for t, p, _, _ in client.published if t == svc._state_topic()]
        assert states, "full state must be published on connect"
        assert states[-1]["mqtt_connected"] is True
        assert states[-1]["print_status"] == "printing"
    finally:
        svc._stop_event.set()


def test_on_connect_registers_camera_off_the_network_thread():
    svc = _service()
    ran_on = []
    done = threading.Event()

    def register():
        ran_on.append(threading.current_thread())
        done.set()

    svc._register_ha_mjpeg_camera = register
    client = FakeMQTTClient()
    svc._client = client
    svc._on_connect(client, None, None, 0)
    try:
        assert done.wait(2.0)
        assert ran_on[0] is not threading.current_thread()
    finally:
        svc._stop_event.set()
