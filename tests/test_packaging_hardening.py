"""Packaging hardening (OPS-12, OPS-14, OPS-19 security parts)."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_container_bind_address_comes_from_flask_host():
    for name in ("Dockerfile", "docker-compose_offline.yaml"):
        text = (ROOT / name).read_text(encoding="utf-8")
        assert '"--host", "0.0.0.0"' not in text, f"{name} overrides FLASK_HOST"


def test_addon_secrets_are_password_fields_and_watchdog_follows_the_port():
    text = (ROOT / "hassio-addon" / "config.yaml").read_text(encoding="utf-8")
    for field in (
        "flask_secret_key",
        "ankerctl_api_key",
        "apprise_key",
        "ha_mqtt_password",
    ):
        assert f"  {field}: password?" in text
    assert "[PORT:4470]" in text


def test_offline_broker_keys_are_private_and_logging_is_quiet():
    certs = (ROOT / "offline" / "setup-certs.sh").read_text(encoding="utf-8")
    assert "chmod 644 server-cert.pem server-key.pem" not in certs
    assert "chmod 600 ca-key.pem server-key.pem" in certs
    conf = (ROOT / "offline" / "mosquitto" / "config" / "mosquitto.conf").read_text(encoding="utf-8")
    assert "log_type all" not in conf


def test_docker_import_verifies_tls_and_cleans_up():
    text = (ROOT / "docker-import.sh").read_text(encoding="utf-8")
    assert " -k " not in text and "rm -f" in text and "-u ankerctl" in text
