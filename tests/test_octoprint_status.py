import time

import pytest

import web

PRINTING = {
    "print": {
        "print_state": "printing",
        "last_filename": "cube.gcode",
        "last_progress": 40,
        "elapsed": 60,
        "remaining": 90,
    },
    "temperature": {"nozzle": 210, "nozzle_target": 215, "bed": 60, "bed_target": 60},
}


class FakeMqtt:
    def __init__(self, last_message_time):
        self.last_message_time = last_message_time

    def get_state(self):
        return PRINTING


@pytest.fixture
def client(monkeypatch):
    for key, value in {"api_key": None, "login": True, "unsupported_device": False}.items():
        monkeypatch.setitem(web.app.config, key, value)
    return web.app.test_client()


def test_status_of_a_running_print(client, monkeypatch):
    monkeypatch.setattr(web, "get_mqtt_service", lambda *_: FakeMqtt(time.time()))
    printer = client.get("/api/printer").get_json()
    assert printer["state"]["text"] == "Printing"
    assert printer["state"]["flags"]["ready"] is False
    assert printer["temperature"]["tool0"] == {"actual": 210, "target": 215, "offset": 0}
    job = client.get("/api/job").get_json()
    assert job["job"]["file"]["name"] == "cube.gcode"
    assert job["job"]["estimatedPrintTime"] == 150
    assert job["progress"]["completion"] == 40


@pytest.mark.parametrize("mqtt", [None, FakeMqtt(0.0)])
def test_silent_printer_is_offline(client, monkeypatch, mqtt):
    monkeypatch.setattr(web, "get_mqtt_service", lambda *_: mqtt)
    assert client.get("/api/printer").status_code == 409
    job = client.get("/api/job").get_json()
    assert job["state"] == "Offline"
    assert job["progress"]["completion"] is None


def test_status_needs_the_api_key(client, monkeypatch):
    monkeypatch.setitem(web.app.config, "api_key", "0123456789abcdef")
    assert client.get("/api/printer").status_code == 401
    assert client.get("/api/job").status_code == 401
