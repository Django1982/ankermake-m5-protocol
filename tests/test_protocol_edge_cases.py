"""Protocol edge cases outside the generated parsers (BUG-16, FORK-07)."""

import socket
from types import SimpleNamespace

import pytest

import libflagship.httpapi as httpapi
from libflagship.megajank import (
    mqtt_checksum_remove,
    simple_decrypt,
    simple_encrypt,
)


def test_mqtt_checksum_remove_rejects_empty_payload():
    with pytest.raises(ValueError):
        mqtt_checksum_remove(b"")


def test_simple_crypt_accepts_empty_input():
    assert simple_decrypt(b"seed", b"") == b""
    assert simple_encrypt(b"seed", b"") == b""


def test_simple_crypt_round_trip_still_works():
    data = b"hello pppp"
    assert simple_decrypt(b"seed", simple_encrypt(b"seed", data)) == data


def test_host_connect_probe_sets_a_timeout(monkeypatch):
    """A black-holed region host must not stall login for the OS SYN timeout."""
    created = []

    class FakeSocket:
        def __init__(self, *args):
            self.timeout = None
            self.closed = False
            created.append(self)

        def settimeout(self, value):
            self.timeout = value

        def connect(self, addr):
            if self.timeout is None:
                raise AssertionError("connect() without a timeout")
            raise socket.timeout("timed out")

        def close(self):
            self.closed = True

    monkeypatch.setattr(httpapi.socket, "socket", FakeSocket)

    assert httpapi._measure_host_connect_time("blackhole.invalid") == float("inf")
    assert created[0].timeout is not None and 0 < created[0].timeout <= 10
    assert created[0].closed


class _Resp:
    ok = True
    status_code = 200
    reason = "OK"

    def __init__(self, payload=None, exc=None):
        self._payload = payload
        self._exc = exc

    def json(self):
        if self._exc:
            raise self._exc
        return self._payload


def _wrapped(resp):
    @httpapi.unwrap_api
    def call(self):
        return resp

    return lambda: call(SimpleNamespace(scope="/v1"))


@pytest.mark.parametrize(
    "resp",
    [
        _Resp(exc=ValueError("Expecting value")),
        _Resp(payload=["not", "a", "dict"]),
        _Resp(payload={"msg": "no code field"}),
    ],
)
def test_unwrap_api_turns_malformed_success_bodies_into_api_errors(resp):
    with pytest.raises(httpapi.APIError):
        _wrapped(resp)()


def test_unwrap_api_still_returns_data_on_success():
    assert _wrapped(_Resp(payload={"code": 0, "data": {"x": 1}}))() == {"x": 1}
