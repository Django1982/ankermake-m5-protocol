"""Guarded integer/float environment parsing (OPS-11).

An empty or malformed numeric environment variable must fall back to the
default with a warning instead of raising at import or config-load time.
"""

import math
import os
import subprocess
import sys
from pathlib import Path

import pytest

import cli.env
from cli.env import env_float, env_int
from cli.model import (
    default_filament_service_config,
    default_home_assistant_config,
    default_timelapse_config,
)
from web.service.history import PrintHistory

REPO_ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def _reset_warned():
    cli.env._warned.clear()
    yield
    cli.env._warned.clear()


def test_env_int_unset_returns_default_without_warning(caplog):
    with caplog.at_level("WARNING"):
        assert env_int("ANKERCTL_TEST_INT", 7, env={}) == 7
    assert caplog.text == ""


def test_env_int_parses_valid_value():
    assert env_int("ANKERCTL_TEST_INT", 7, env={"ANKERCTL_TEST_INT": " 42 "}) == 42


@pytest.mark.parametrize("raw", ["", "   ", "abc", "1.5", "0x10"])
def test_env_int_bad_value_falls_back_with_warning(caplog, raw):
    with caplog.at_level("WARNING"):
        assert env_int("ANKERCTL_TEST_INT", 7, env={"ANKERCTL_TEST_INT": raw}) == 7
    assert "ANKERCTL_TEST_INT" in caplog.text


def test_env_int_min_value_falls_back_with_warning(caplog):
    with caplog.at_level("WARNING"):
        assert env_int("ANKERCTL_TEST_INT", 7, min_value=1, env={"ANKERCTL_TEST_INT": "0"}) == 7
    assert "smaller than 1" in caplog.text


def test_env_float_parses_and_coerces_default():
    assert env_float("ANKERCTL_TEST_FLOAT", 2, env={}) == 2.0
    assert isinstance(env_float("ANKERCTL_TEST_FLOAT", 2, env={}), float)
    assert env_float("ANKERCTL_TEST_FLOAT", 2, env={"ANKERCTL_TEST_FLOAT": "0.25"}) == 0.25


@pytest.mark.parametrize("raw", ["", "abc", "nan", "inf", "-inf"])
def test_env_float_bad_value_falls_back_with_warning(caplog, raw):
    with caplog.at_level("WARNING"):
        value = env_float("ANKERCTL_TEST_FLOAT", 1.5, env={"ANKERCTL_TEST_FLOAT": raw})
    assert value == 1.5 and math.isfinite(value)
    assert "ANKERCTL_TEST_FLOAT" in caplog.text


def test_env_warning_is_logged_once_per_variable_and_value(caplog):
    env = {"ANKERCTL_TEST_INT": "abc"}
    with caplog.at_level("WARNING"):
        env_int("ANKERCTL_TEST_INT", 7, env=env)
        env_int("ANKERCTL_TEST_INT", 7, env=env)
    assert caplog.text.count("ANKERCTL_TEST_INT") == 1


@pytest.mark.parametrize(
    "name",
    [
        "TIMELAPSE_INTERVAL_SEC",
        "TIMELAPSE_MAX_VIDEOS",
    ],
)
@pytest.mark.parametrize("raw", ["", "not-a-number"])
def test_timelapse_defaults_survive_bad_env(monkeypatch, name, raw):
    monkeypatch.setenv(name, raw)
    cfg = default_timelapse_config()
    assert cfg["interval"] == 30
    assert cfg["max_videos"] == 10


@pytest.mark.parametrize("raw", ["", "port"])
def test_home_assistant_defaults_survive_bad_port(monkeypatch, raw):
    monkeypatch.setenv("HA_MQTT_PORT", raw)
    assert default_home_assistant_config()["mqtt_port"] == 1883


@pytest.mark.parametrize(
    "name,key,expected",
    [
        ("FILAMENT_MANUAL_SWAP_PREHEAT_TEMP_C", "manual_swap_preheat_temp_c", 180),
        ("FILAMENT_QUICK_MOVE_LENGTH_MM", "quick_move_length_mm", 40.0),
        ("FILAMENT_SWAP_PRIME_LENGTH_MM", "swap_prime_length_mm", 10.0),
        ("FILAMENT_SWAP_UNLOAD_LENGTH_MM", "swap_unload_length_mm", 40.0),
        ("FILAMENT_SWAP_LOAD_LENGTH_MM", "swap_load_length_mm", 120.0),
        ("FILAMENT_SWAP_HOME_PAUSE_S", "swap_home_pause_s", 70.0),
        ("FILAMENT_SWAP_HOME_SETTLE_S", "swap_home_pause_s", 70.0),
    ],
)
def test_filament_defaults_survive_bad_env(monkeypatch, name, key, expected):
    monkeypatch.setenv(name, "bogus")
    assert default_filament_service_config()[key] == expected


def test_filament_home_pause_falls_back_to_settle_alias(monkeypatch):
    monkeypatch.setenv("FILAMENT_SWAP_HOME_PAUSE_S", "")
    monkeypatch.setenv("FILAMENT_SWAP_HOME_SETTLE_S", "12.5")
    assert default_filament_service_config()["swap_home_pause_s"] == 12.5


@pytest.mark.parametrize("raw", ["", "ninety"])
def test_print_history_survives_bad_env(monkeypatch, tmp_path, raw):
    monkeypatch.setenv("PRINT_HISTORY_RETENTION_DAYS", raw)
    monkeypatch.setenv("PRINT_HISTORY_MAX_ENTRIES", raw)
    history = PrintHistory(db_path=tmp_path / "history.db", retention_days=30, max_entries=50)
    assert history._retention_days == 30
    assert history._max_entries == 50


def test_print_history_env_still_wins_when_valid(monkeypatch, tmp_path):
    monkeypatch.setenv("PRINT_HISTORY_RETENTION_DAYS", "5")
    monkeypatch.setenv("PRINT_HISTORY_MAX_ENTRIES", "6")
    history = PrintHistory(db_path=tmp_path / "history.db", retention_days=30, max_entries=50)
    assert history._retention_days == 5
    assert history._max_entries == 6


def test_web_import_survives_bad_filament_timing_env():
    """The swap-wizard constants are evaluated when ``web`` is imported."""
    env = dict(os.environ)
    for name in (
        "FILAMENT_SWAP_HOME_READY_TEMP_C",
        "FILAMENT_SWAP_HOME_PAUSE_S",
        "FILAMENT_SWAP_COOLDOWN_DELAY_S",
        "FILAMENT_SWAP_MOTION_SETTLE_S",
        "FILAMENT_SWAP_PARK_MIN_TRAVEL_MM",
        "FILAMENT_SERVICE_TARGET_ACK_TIMEOUT_S",
        "FILAMENT_SERVICE_TEMP_MAX_AGE_S",
    ):
        env[name] = "bogus"
    env.pop("ANKERCTL_LOG_DIR", None)
    code = (
        "import web; "
        "print(web.FILAMENT_SERVICE_SWAP_HOME_READY_TEMP_C, "
        "web.FILAMENT_SERVICE_SWAP_HOME_SETTLE_S, "
        "web.FILAMENT_SERVICE_SWAP_COOLDOWN_DELAY_S, "
        "web.FILAMENT_SERVICE_SWAP_MOTION_SETTLE_S, "
        "web.FILAMENT_SERVICE_SWAP_PARK_MIN_TRAVEL_MM, "
        "web.FILAMENT_SERVICE_TARGET_ACK_TIMEOUT_S, "
        "web.FILAMENT_SERVICE_TEMP_MAX_AGE_S)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        check=False,
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split() == ["180", "70.0", "0.75", "1.0", "250.0", "3.0", "15.0"]
