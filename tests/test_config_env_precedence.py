"""Config-file vs environment precedence for env-backed settings (OPS-10).

Default (unchanged until v2.0.0): a value stored in the config file wins over
the environment, but the shadowing is reported once per variable. With
ANKERCTL_ENV_OVERRIDES_CONFIG=1 an explicitly set environment value wins.
"""

import pytest

import cli.model
from cli.model import Account, Config


ENV_VARS = (
    "ANKERCTL_ENV_OVERRIDES_CONFIG",
    "TIMELAPSE_ENABLED",
    "TIMELAPSE_INTERVAL_SEC",
    "TIMELAPSE_MAX_VIDEOS",
    "TIMELAPSE_SAVE_PERSISTENT",
    "TIMELAPSE_CAPTURES_DIR",
    "TIMELAPSE_LIGHT",
    "TIMELAPSE_CAMERA_SOURCE",
    "HA_MQTT_ENABLED",
    "HA_MQTT_HOST",
    "HA_MQTT_PORT",
    "HA_MQTT_USER",
    "HA_MQTT_PASSWORD",
    "HA_MQTT_DISCOVERY_PREFIX",
    "FILAMENT_ALLOW_LEGACY_SWAP",
    "FILAMENT_MANUAL_SWAP_PREHEAT_TEMP_C",
    "FILAMENT_QUICK_MOVE_LENGTH_MM",
    "FILAMENT_SWAP_PRIME_LENGTH_MM",
    "FILAMENT_SWAP_UNLOAD_LENGTH_MM",
    "FILAMENT_SWAP_LOAD_LENGTH_MM",
    "FILAMENT_SWAP_HOME_PAUSE_S",
    "FILAMENT_SWAP_HOME_SETTLE_S",
)


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    for name in ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    cli.model._env_shadow_warned.clear()
    yield
    cli.model._env_shadow_warned.clear()


def _load(**sections):
    return Config.from_dict(
        {
            "account": Account(
                auth_token="token",
                region="eu",
                user_id="user-1",
                email="printer@example.com",
            ),
            "printers": [],
            **sections,
        }
    )


def test_config_file_wins_by_default_and_shadowing_is_reported_once(monkeypatch, caplog):
    monkeypatch.setenv("TIMELAPSE_INTERVAL_SEC", "60")
    monkeypatch.setenv("HA_MQTT_ENABLED", "true")

    with caplog.at_level("WARNING"):
        cfg = _load(timelapse={"interval": 30}, home_assistant={"enabled": False})
        _load(timelapse={"interval": 30}, home_assistant={"enabled": False})

    assert cfg.timelapse["interval"] == 30
    assert cfg.home_assistant["enabled"] is False
    assert caplog.text.count("TIMELAPSE_INTERVAL_SEC") == 1
    assert caplog.text.count("HA_MQTT_ENABLED") == 1
    assert "ANKERCTL_ENV_OVERRIDES_CONFIG" in caplog.text


def test_no_report_when_env_matches_file_or_key_not_in_file(monkeypatch, caplog):
    monkeypatch.setenv("TIMELAPSE_INTERVAL_SEC", "30")
    monkeypatch.setenv("TIMELAPSE_MAX_VIDEOS", "4")

    with caplog.at_level("WARNING"):
        cfg = _load(timelapse={"interval": 30})

    assert cfg.timelapse["interval"] == 30
    assert cfg.timelapse["max_videos"] == 4  # not in the file: env default applies
    assert caplog.text == ""


def test_no_report_without_env(caplog):
    with caplog.at_level("WARNING"):
        cfg = _load(timelapse={"interval": 45}, home_assistant={"mqtt_port": 1884})
    assert cfg.timelapse["interval"] == 45
    assert cfg.home_assistant["mqtt_port"] == 1884
    assert caplog.text == ""


def test_shadow_report_never_contains_secret_values(monkeypatch, caplog):
    monkeypatch.setenv("HA_MQTT_PASSWORD", "env-secret-value")

    with caplog.at_level("WARNING"):
        cfg = _load(home_assistant={"mqtt_password": "file-secret-value"})

    assert cfg.home_assistant["mqtt_password"] == "file-secret-value"
    assert "HA_MQTT_PASSWORD" in caplog.text
    assert "env-secret-value" not in caplog.text
    assert "file-secret-value" not in caplog.text


@pytest.mark.parametrize("flag", ["1", "true", "yes"])
def test_opt_in_makes_environment_win(monkeypatch, caplog, flag):
    monkeypatch.setenv("ANKERCTL_ENV_OVERRIDES_CONFIG", flag)
    monkeypatch.setenv("TIMELAPSE_ENABLED", "true")
    monkeypatch.setenv("TIMELAPSE_INTERVAL_SEC", "60")
    monkeypatch.setenv("HA_MQTT_HOST", "broker.lan")
    monkeypatch.setenv("HA_MQTT_PORT", "8883")
    monkeypatch.setenv("FILAMENT_QUICK_MOVE_LENGTH_MM", "12.5")
    monkeypatch.setenv("FILAMENT_SWAP_HOME_SETTLE_S", "33")

    with caplog.at_level("WARNING"):
        cfg = _load(
            timelapse={"enabled": False, "interval": 30},
            home_assistant={"mqtt_host": "localhost", "mqtt_port": 1883},
            filament_service={"quick_move_length_mm": 40.0, "swap_home_pause_s": 70.0},
        )

    assert cfg.timelapse["enabled"] is True
    assert cfg.timelapse["interval"] == 60
    assert cfg.home_assistant["mqtt_host"] == "broker.lan"
    assert cfg.home_assistant["mqtt_port"] == 8883
    assert cfg.filament_service["quick_move_length_mm"] == 12.5
    assert cfg.filament_service["swap_home_pause_s"] == 33.0
    assert "takes precedence" not in caplog.text


def test_opt_in_ignores_empty_or_malformed_env(monkeypatch):
    monkeypatch.setenv("ANKERCTL_ENV_OVERRIDES_CONFIG", "1")
    monkeypatch.setenv("TIMELAPSE_INTERVAL_SEC", "soon")
    monkeypatch.setenv("HA_MQTT_HOST", "")
    monkeypatch.setenv("TIMELAPSE_ENABLED", "")

    cfg = _load(
        timelapse={"enabled": True, "interval": 45},
        home_assistant={"mqtt_host": "broker.lan"},
    )

    assert cfg.timelapse["interval"] == 45
    assert cfg.timelapse["enabled"] is True
    assert cfg.home_assistant["mqtt_host"] == "broker.lan"


@pytest.mark.parametrize("flag", ["", "0", "false", "no"])
def test_opt_in_flag_off_values_keep_default(monkeypatch, flag):
    monkeypatch.setenv("ANKERCTL_ENV_OVERRIDES_CONFIG", flag)
    monkeypatch.setenv("TIMELAPSE_INTERVAL_SEC", "60")
    cfg = _load(timelapse={"interval": 30})
    assert cfg.timelapse["interval"] == 30
