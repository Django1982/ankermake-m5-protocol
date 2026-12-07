"""Last v1.12.0 fixes: session lifetime parsing, Apprise download temp files."""

import os
from datetime import timedelta
from types import SimpleNamespace

import flask
import pytest
import requests

import web
from libflagship.notifications import apprise_client
from libflagship.notifications.apprise_client import AppriseClient


@pytest.mark.parametrize(
    "raw, expected",
    [
        (None, timedelta(days=365)),
        ("", timedelta(days=365)),
        ("abc", timedelta(days=365)),
        ("-5", timedelta(days=365)),
        ("3600", timedelta(seconds=3600)),
        (" 86400 ", timedelta(seconds=86400)),
    ],
)
def test_session_lifetime_is_parsed_and_never_crashes(raw, expected):
    fresh = flask.Flask("t")
    env = {} if raw is None else {"FLASK_PERMANENT_SESSION_LIFETIME": raw}
    web._configure_session_lifetime(fresh, env)
    assert fresh.config["PERMANENT_SESSION_LIFETIME"] == expected


def test_failed_attachment_download_leaves_no_temp_file(monkeypatch, tmp_path):
    monkeypatch.setattr(apprise_client.tempfile, "tempdir", str(tmp_path))
    monkeypatch.setattr(apprise_client, "check_untrusted_url", lambda url: url)

    class Response:
        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size):
            yield b"partial"
            raise requests.ConnectionError("dropped mid-download")

        def close(self):
            pass

    monkeypatch.setattr(apprise_client.requests, "get", lambda *a, **k: Response())
    monkeypatch.setattr(
        apprise_client.requests,
        "post",
        lambda *a, **k: SimpleNamespace(status_code=200, ok=True, text="{}", json=dict),
    )
    client = AppriseClient(
        {
            "enabled": True,
            "server_url": "http://apprise.lan",
            "key": "k",
            "events": {"print_finished": True},
        }
    )
    client.send("print_finished", title="t", body="b", attachments=["https://example.com/a.jpg"])
    assert os.listdir(tmp_path) == []
