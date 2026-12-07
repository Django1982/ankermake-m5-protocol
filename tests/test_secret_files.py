"""Secret files and verified positive controls (SEC-16, SEC-18).

SEC-16: secret files are created 0600 from the first byte (they were written with the default
umask, then chmod-ed); concurrent config saves no longer share one temporary file; an existing
flask_secret.key with loose permissions is tightened.

SEC-18: the controls the audit verified as correct stay correct: same-site redirects, constant
time key comparison, the config deserialisation allowlist, and no dangerous deserialisers.
"""

import ast
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from cli.config import BaseConfigManager

ROOT = Path(__file__).resolve().parents[1]


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_config_save_is_private_from_the_first_byte(tmp_path, monkeypatch):
    """The temporary file is 0600 when it is created; no chmod afterwards (SEC-16)."""
    manager = BaseConfigManager(SimpleNamespace(user_config_path=tmp_path), classes=())
    chmods = []
    monkeypatch.setattr(os, "chmod", lambda *a, **k: chmods.append(a))
    monkeypatch.setattr(Path, "chmod", lambda self, *a, **k: chmods.append((self, *a)))
    old_umask = os.umask(0o022)
    try:
        manager.save("default", {"a": 1})
    finally:
        os.umask(old_umask)
    assert not chmods, "a chmod after writing leaves a window with the umask's mode"
    assert _mode(manager.config_path("default")) == 0o600


def test_concurrent_saves_do_not_share_a_temp_file(tmp_path):
    manager = BaseConfigManager(SimpleNamespace(user_config_path=tmp_path), classes=())
    errors = []

    def worker(n):
        try:
            for i in range(30):
                manager.save("default", {"writer": n, "i": i})
        except Exception as exc:  # any failure is the bug
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(n,)) for n in range(6)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert not errors
    assert not list(tmp_path.glob("*.tmp*"))


def test_flask_secret_file_is_private(tmp_path):
    import web

    path = tmp_path / "flask_secret.key"
    path.write_text("x" * 32)
    os.chmod(path, 0o644)
    web._ensure_private_secret_file(path)
    assert _mode(path) == 0o600
    fresh = tmp_path / "new.key"
    value = web._ensure_private_secret_file(fresh)
    assert _mode(fresh) == 0o600 and len(value) >= 24


# --- SEC-18 positive controls -------------------------------------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        "//evil",
        "///evil",
        "/\\evil",
        "/\t/evil",
        "/\n/evil",
        "https://evil",
        "javascript:alert(1)",
        "\\\\evil",
    ],
)
def test_redirect_target_stays_on_site(target):
    import web
    from web import app

    with app.test_request_context():
        out = web._safe_same_site_redirect_target(target)
    from urllib.parse import urlsplit

    parts = urlsplit(out)
    assert out.startswith("/") and not out.startswith("//") and not parts.scheme and not parts.netloc


def test_config_loader_rejects_unknown_types(tmp_path):
    manager = BaseConfigManager(SimpleNamespace(user_config_path=tmp_path), classes=())
    (tmp_path / "default.json").write_text('{"__type__": "os.system", "x": 1}')
    loaded = manager.load("default", None)
    assert not callable(loaded)


def test_no_dangerous_deserialisers_or_eval():
    banned = {
        ("pickle", "loads"),
        ("pickle", "load"),
        ("yaml", "load"),
        ("marshal", "loads"),
    }
    offenders = []
    for path in [
        *ROOT.glob("cli/**/*.py"),
        *ROOT.glob("web/**/*.py"),
        *ROOT.glob("libflagship/**/*.py"),
        ROOT / "ankerctl.py",
    ]:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                f = node.func
                if isinstance(f, ast.Name) and f.id in {"eval", "exec"}:
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} {f.id}()")
                if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and (f.value.id, f.attr) in banned:
                    offenders.append(f"{path.relative_to(ROOT)}:{node.lineno} {f.value.id}.{f.attr}()")
    assert not offenders, offenders


def test_key_comparisons_are_constant_time():
    source = (ROOT / "web" / "__init__.py").read_text(encoding="utf-8")
    assert "== api_key" not in source and "api_key ==" not in source
