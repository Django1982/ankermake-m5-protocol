"""MqttQueue and the timelapse routes when an optional service failed to init.

MqttQueue.worker_init() sets self._ha / self._timelapse to None when the
Home Assistant or timelapse service cannot be created. Every caller must then
treat the integration as absent instead of raising AttributeError.
"""

import threading
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from web import app
from web.service.mqtt import MqttQueue, PrintState


def _queue_without_optional_services():
    queue = object.__new__(MqttQueue)
    queue.printer_index = 0
    queue._printer_name = "Printer"
    queue._printer_sn = "TEST-SN"
    queue._ha = None
    queue._timelapse = None
    queue._notifier = SimpleNamespace(
        is_event_enabled=lambda event: False,
        progress_interval=lambda default=25: 25,
        progress_max=lambda: None,
    )
    queue._history = SimpleNamespace(
        record_start=lambda *a, **k: None,
        record_finish=lambda *a, **k: None,
        record_fail=lambda *a, **k: None,
        update_preview_url=lambda *a, **k: None,
    )
    queue._send_event = lambda *a, **k: None
    queue._z_offset_steps = None
    queue._z_offset_updated_at = 0.0
    queue._z_offset_seq = 0
    queue._z_offset_cond = threading.Condition()
    queue._state_lock = threading.RLock()
    queue._gcode_layer_count = None
    queue._last_message_time = 0.0
    queue._nozzle_temp = None
    queue._nozzle_temp_target = None
    queue._bed_temp = None
    queue._bed_temp_target = None
    queue._fan_speed = None
    queue._filament_state = "unknown"
    queue._filament_change_value = None
    queue._filament_change_progress = None
    queue._filament_change_step_len = None
    queue._filament_vendor = None
    queue._filament_type = None
    queue._filament_metadata_source = None
    queue._control_username = "tester"
    queue._control_user_id = "user"
    queue._debug_log_payloads = False
    queue._record_printer_alert = lambda **kwargs: None
    queue._reset_print_state()
    return queue


def test_forward_to_ha_without_ha_service():
    queue = _queue_without_optional_services()
    queue._state = PrintState.PRINTING
    queue._forward_to_ha({"commandType": 1003, "currentTemp": 21500, "targetTemp": 22000})
    queue._forward_to_ha({"commandType": 1001, "progress": 50, "name": "cube.gcode"})


def test_record_failure_without_ha_or_timelapse():
    queue = _queue_without_optional_services()
    queue._state = PrintState.PRINTING
    queue._record_failure({"name": "cube.gcode"}, 10, "failed")


def test_worker_stop_without_ha_service():
    queue = _queue_without_optional_services()
    queue.worker_stop()


def test_print_lifecycle_without_ha_or_timelapse():
    queue = _queue_without_optional_services()
    for payload in (
        {"commandType": 1000, "value": 1, "name": "cube.gcode"},
        {"commandType": 1001, "progress": 5000, "name": "cube.gcode"},
        {"commandType": 1000, "value": 2},
        {"commandType": 1000, "value": 1},
        {"commandType": 1001, "progress": 10000, "name": "cube.gcode"},
        {"commandType": 1000, "value": 0},
    ):
        queue._handle_notification(payload)


class _Services:
    def __init__(self, mqtt):
        self._mqtt = mqtt
        self.svcs = {}

    @contextmanager
    def borrow(self, name, timeout=None):
        yield self._mqtt


@pytest.mark.parametrize(
    "method,path",
    [
        ("get", "/api/timelapses"),
        ("get", "/api/timelapse-snapshots"),
        ("get", "/api/timelapse/cube.mp4"),
        ("delete", "/api/timelapse/cube.mp4"),
        ("get", "/api/timelapse-snapshot/c1/frame.jpg"),
        ("delete", "/api/timelapse-snapshot/c1"),
        ("delete", "/api/timelapse-snapshot/c1/frame.jpg"),
    ],
)
def test_timelapse_routes_without_timelapse_service(method, path):
    client = app.test_client()
    old = {"login": app.config.get("login"), "api_key": app.config.get("api_key")}
    old_svc = app.svc
    app.config["login"] = True
    app.config["api_key"] = None
    app.svc = _Services(SimpleNamespace(timelapse=None))
    try:
        response = getattr(client, method)(path)
    finally:
        app.svc = old_svc
        for key, value in old.items():
            app.config[key] = value
    assert response.status_code == 503
