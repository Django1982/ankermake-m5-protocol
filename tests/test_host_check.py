import pytest

import web
from web.hosts import is_trusted_host


@pytest.mark.parametrize(
    "host",
    [
        "127.0.0.1:4470",
        "[::1]:4470",
        "192.168.1.5",
        "localhost:4470",
        "nas:4470",
        "nas.local",
        "pi.fritz.box",
        "box.tail1234.ts.net",
        "printer.example.org:443",
    ],
)
def test_trusted_hosts(monkeypatch, host):
    monkeypatch.setenv("ANKERCTL_ALLOWED_HOSTS", "printer.example.org")
    assert is_trusted_host(host)


@pytest.mark.parametrize("host", ["evil.example:4470", "127.0.0.1.evil.example"])
def test_public_names_are_refused(monkeypatch, host):
    monkeypatch.delenv("ANKERCTL_ALLOWED_HOSTS", raising=False)
    assert not is_trusted_host(host)


@pytest.mark.parametrize("api_key, status", [(None, 403), ("0123456789abcdef", 200)])
def test_check_applies_only_without_api_key(monkeypatch, api_key, status):
    monkeypatch.setitem(web.app.config, "api_key", api_key)
    monkeypatch.setitem(web.app.config, "login", False)
    response = web.app.test_client().get("/api/health", base_url="http://evil.example")
    assert response.status_code == status
