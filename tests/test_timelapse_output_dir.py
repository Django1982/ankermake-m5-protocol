"""Timelapse output directories are confined to the captures base (SEC-04).

``output_dir`` came from the settings API unchecked; the timelapse service then created it,
listed and served files from it, and recursively deleted snapshot directories under it.  It must
now resolve (symlinks followed) inside an allowed base: ``<config root>/captures`` or the
administrator's ``TIMELAPSE_CAPTURES_DIR``.
"""

import os
from types import SimpleNamespace

import pytest

import web.timelapse_settings as tls
from web.service.timelapse import TimelapseService

from test_security_validation import _base_config


@pytest.fixture
def base(tmp_path, monkeypatch):
    root = tmp_path / "captures"
    root.mkdir()
    monkeypatch.setenv("TIMELAPSE_CAPTURES_DIR", str(root))
    return root


def test_confine_accepts_the_base_and_its_subdirectories(base):
    assert tls.confine_output_dir(str(base)) == os.path.realpath(base)
    assert tls.confine_output_dir(str(base / "printer-1")) == os.path.realpath(base / "printer-1")


@pytest.mark.parametrize("bad", ["/etc", "/tmp", "/", "~", "{base}/../..", "{base}/../elsewhere"])
def test_confine_rejects_paths_outside(base, bad):
    with pytest.raises(ValueError):
        tls.confine_output_dir(bad.format(base=base))


def test_confine_follows_symlinks(base, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (base / "escape").symlink_to(outside)
    with pytest.raises(ValueError):
        tls.confine_output_dir(str(base / "escape" / "x"))


def test_api_update_rejects_outside_dir_and_keeps_config(base):
    cfg = _base_config()
    before = tls.resolve_timelapse_settings(cfg, 0)["output_dir"]
    with pytest.raises(ValueError):
        tls.update_timelapse_settings(cfg, 0, {"output_dir": "/etc"})
    assert tls.resolve_timelapse_settings(cfg, 0)["output_dir"] == before


def test_api_update_accepts_subdirectory(base):
    cfg = _base_config()
    new = tls.update_timelapse_settings(cfg, 0, {"output_dir": str(base / "m5")})
    assert new["output_dir"] == os.path.realpath(base / "m5")


def test_service_refuses_a_stored_outside_dir(base, tmp_path):
    manager = SimpleNamespace(config_root=tmp_path / "cfgroot")
    svc = object.__new__(TimelapseService)
    svc._config_manager = manager
    svc._captures_dir = str(base)
    assert svc._apply_captures_dir("/etc") is False
    assert svc._captures_dir == str(base)
    assert svc._apply_captures_dir(str(base / "ok")) is True
    assert svc._captures_dir == os.path.realpath(base / "ok")
