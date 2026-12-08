"""
This module is designed to implement a Flask web server for video
streaming and handling other functionalities of AnkerMake M5.
It also implements various services, routes and functions including.

Methods:
    - startup(): Registers required services on server start

Routes:
    - /ws/mqtt: Handles receiving and sending messages on the 'mqttqueue' stream service through websocket
    - /ws/pppp-state: Provides the status of the 'pppp' stream service through websocket
    - /ws/video: Handles receiving and sending messages on the 'videoqueue' stream service through websocket
    - /ws/ctrl: Handles controlling of light and video quality through websocket
    - /video: Handles the video streaming/downloading feature in the Flask app
    - /: Renders the html template for the root route, which is the homepage of the Flask app
    - /api/version: Returns the version details of api and server as dictionary
    - /api/ankerctl/config/upload: Handles the uploading of configuration file \
        to Flask server and returns a HTML redirect response
    - /api/ankerctl/config/login: Performs email/password login and saves configuration
    - /api/ankerctl/server/reload: Reloads the Flask server and returns a HTML redirect response
    - /api/files/local: Handles the uploading of files to Flask server and returns a dictionary containing file details

Functions:
    - webserver(config, host, port, **kwargs): Starts the Flask webserver

Services:
    - util: Houses utility services for use in the web module
    - config: Handles configuration manipulation for ankerctl
"""
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import shutil
import stat
import subprocess
import threading
import time
from collections import deque
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

log = logging.getLogger("web")


class _AccessLogNoiseFilter(logging.Filter):
    _IGNORED_SUBSTRINGS = (
        '"GET /static/',
        '"GET /favicon.ico',
        '"GET /api/console/logs',
        '"GET /api/printer/alerts',
        '"GET /api/printer/runtime-state',
        '"GET /api/camera/frame',
        '"GET /api/camera/stream',
        '"GET /api/filaments/service/swap',
    )

    def filter(self, record):
        message = record.getMessage()
        return not any(fragment in message for fragment in self._IGNORED_SUBSTRINGS)


def _configure_access_log_noise():
    werkzeug_log = logging.getLogger("werkzeug")
    if not any(isinstance(f, _AccessLogNoiseFilter) for f in werkzeug_log.filters):
        werkzeug_log.addFilter(_AccessLogNoiseFilter())


class _ConsoleLogBuffer:
    def __init__(self, max_lines=2000):
        self._entries = deque(maxlen=max_lines)
        self._next_id = 1
        self._lock = threading.Lock()

    @property
    def max_lines(self):
        return self._entries.maxlen or 0

    def append(self, text):
        text = str(text or "").rstrip("\r\n")
        if not text:
            return None
        with self._lock:
            entry = {"id": self._next_id, "text": text}
            self._entries.append(entry)
            self._next_id += 1
            return entry["id"]

    def snapshot(self, *, limit=200, after_id=None):
        limit = max(1, min(int(limit), self.max_lines or 1))
        with self._lock:
            entries = list(self._entries)

        first_id = entries[0]["id"] if entries else 0
        last_id = entries[-1]["id"] if entries else 0
        truncated = False

        if after_id is None:
            selected = entries[-limit:]
        else:
            try:
                after_id = int(after_id)
            except (TypeError, ValueError):
                after_id = 0

            if entries and after_id < first_id - 1:
                truncated = True

            selected = [entry for entry in entries if entry["id"] > after_id]
            if len(selected) > limit:
                truncated = True
                selected = selected[-limit:]

        return {
            "entries": [dict(entry) for entry in selected],
            "first_id": first_id,
            "last_id": last_id,
            "next_after": last_id,
            "truncated": truncated,
            "max_lines": self.max_lines,
        }


class _ConsoleLogFormatter(logging.Formatter):
    _MARKS = {
        logging.CRITICAL: "!",
        logging.ERROR: "E",
        logging.WARNING: "W",
        logging.INFO: "*",
        logging.DEBUG: "D",
    }

    def format(self, record):
        message = record.getMessage()
        if record.exc_info:
            # Reuse exc_text: cli.redact's record factory has already removed secrets from it.
            exc_text = record.exc_text or self.formatException(record.exc_info)
            message = f"{message}\n{exc_text}"
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"
        message = cli.redact.redact(message)  # the console is shared; redact whatever got here
        mark = self._MARKS.get(record.levelno, "*")
        lines = str(message or "").splitlines() or [""]
        return "\n".join(([f"[{mark}] {lines[0]}"] + lines[1:]))


class _ConsoleLogBufferHandler(logging.Handler):
    def __init__(self, buffer):
        super().__init__(level=logging.DEBUG)
        self.buffer = buffer
        self._ankerctl_console_buffer_handler = True

    def emit(self, record):
        try:
            formatted = self.format(record)
            for line in str(formatted).splitlines():
                self.buffer.append(line)
        except Exception:
            self.handleError(record)


class _PrinterAlertBuffer:
    def __init__(self, max_entries=100):
        self._entries = deque(maxlen=max_entries)
        self._next_id = 1
        self._recent_keys = {}
        self._lock = threading.Lock()

    @property
    def max_entries(self):
        return self._entries.maxlen or 0

    def append(
        self,
        *,
        printer_index,
        printer_name,
        alert_type,
        title,
        message,
        level="warning",
        cooldown_sec=30,
    ):
        message = str(message or "").strip()
        if not message:
            return None

        title = str(title or "").strip() or message
        level = str(level or "warning").strip() or "warning"
        alert_key = f"{printer_index}:{alert_type}:{title}:{message}"
        now = time.monotonic()

        with self._lock:
            if cooldown_sec:
                last_seen = self._recent_keys.get(alert_key)
                if last_seen is not None and now - last_seen < float(cooldown_sec):
                    return None
            self._recent_keys[alert_key] = now
            stale_before = now - max(float(cooldown_sec or 0) * 4, 60.0)
            self._recent_keys = {
                key: seen_at
                for key, seen_at in self._recent_keys.items()
                if seen_at >= stale_before
            }

            entry = {
                "id": self._next_id,
                "created_at": time.time(),
                "printer_index": printer_index,
                "printer_name": printer_name,
                "type": alert_type,
                "title": title,
                "message": message,
                "level": level,
            }
            self._entries.append(entry)
            self._next_id += 1
            return entry["id"]

    def snapshot(self, *, limit=50, after_id=None):
        limit = max(1, min(int(limit), self.max_entries or 1))
        with self._lock:
            entries = list(self._entries)

        first_id = entries[0]["id"] if entries else 0
        last_id = entries[-1]["id"] if entries else 0
        truncated = False

        if after_id is None:
            selected = entries[-limit:]
        else:
            try:
                after_id = int(after_id)
            except (TypeError, ValueError):
                after_id = 0

            if entries and after_id < first_id - 1:
                truncated = True

            selected = [entry for entry in entries if entry["id"] > after_id]
            if len(selected) > limit:
                truncated = True
                selected = selected[-limit:]

        return {
            "entries": [dict(entry) for entry in selected],
            "first_id": first_id,
            "last_id": last_id,
            "next_after": last_id,
            "truncated": truncated,
            "max_entries": self.max_entries,
        }


from secrets import token_urlsafe as token
from flask import Flask, request, render_template, Response, session, url_for, jsonify, has_request_context
from flask_sock import Sock
from simple_websocket.errors import ConnectionClosed
from user_agents import parse as user_agent_parse

from libflagship import ROOT_DIR
import libflagship.httpapi
import libflagship.logincache
from libflagship.notifications import AppriseClient
from libflagship.pppp import P2PSubCmdType

from web.lib.service import ServiceManager, RunState, ServiceStoppedError, ServiceUnavailableError

import web.config
import web.camera
import web.hosts
import web.octoprint
import web.platform
import web.timelapse_settings
import web.util

import cli.redact
import cli.util
import cli.config
import cli.countrycodes
import cli.mqtt
from cli.model import (
    UPLOAD_RATE_MBPS_CHOICES,
    default_apprise_config,
    default_notifications_config,
    merge_dict_defaults,
)
from cli.env import env_float, env_int


app = Flask(__name__, root_path=ROOT_DIR, static_folder="static", template_folder="static")
app.config.from_prefixed_env()
# secret_key is required for session cookies and flash() to function.
# Run after from_prefixed_env() so env var wins; fall back to a random token
# if FLASK_SECRET_KEY is absent or set to an empty string.
if not app.secret_key:
    app.secret_key = token(24)
app.svc = ServiceManager()
app.filament_swap_lock = threading.Lock()
app.filament_swap_state = {}
app.filament_swap_threads = {}
app.pppp_probe_lock = threading.Lock()
app.printer_switch_lock = threading.Lock()


def _default_pppp_probe_state():
    return {
        "result": None,          # None=never probed, True=reachable, False=unreachable
        "last_time": 0.0,        # time.monotonic() of last completed probe
        "fail_count": 0,         # consecutive failures since last success
        "thread": None,          # current probe Thread or None
        "client_count": 0,       # active WS clients watching pppp-state
    }


app.pppp_probe = {
    "per_printer": {},
}


def _env_int(name, default, min_value=1, env=None):
    return env_int(name, default, min_value=min_value, env=env)


def _ffmpeg_path():
    found = shutil.which("ffmpeg")
    if found:
        return found

    cached = getattr(_ffmpeg_path, "_cached", None)
    if cached and os.path.isfile(cached):
        return cached

    local_app_data = os.getenv("LOCALAPPDATA")
    if local_app_data:
        packages_dir = os.path.join(local_app_data, "Microsoft", "WinGet", "Packages")
        if os.path.isdir(packages_dir):
            for root, _, files in os.walk(packages_dir):
                if "ffmpeg.exe" in files:
                    candidate = os.path.join(root, "ffmpeg.exe")
                    _ffmpeg_path._cached = candidate
                    return candidate

    return None


def _ffmpeg_available():
    return _ffmpeg_path() is not None


def _split_request_host(host):
    """Split a Host header value into (host, port) for display.

    An IPv6 literal keeps its brackets ("[::1]:4470" -> ("[::1]", "4470")),
    so "host:port" rebuilt from the parts stays valid. The port defaults to
    "80" when absent.
    """
    if host.startswith("["):
        end = host.find("]")
        if end != -1:
            port = host[end + 1:]
            return host[:end + 1], (port[1:] if port.startswith(":") and port[1:] else "80")
    if ":" in host:
        name, port = host.split(":", 1)
        return name, port or "80"
    return host, "80"


SNAPSHOT_FRAME_WAIT_SEC = 3.0
SNAPSHOT_FRAME_MAX_AGE_SEC = 2.0
SNAPSHOT_FFMPEG_TIMEOUT_SEC = 30
VIDEO_STREAM_QUEUE_MAX = 30
MQTT_STREAM_QUEUE_MAX = 500
UPLOAD_STREAM_QUEUE_MAX = 500


def _video_has_recent_frame(vq, wait_sec=SNAPSHOT_FRAME_WAIT_SEC, max_age_sec=SNAPSHOT_FRAME_MAX_AGE_SEC):
    if not hasattr(vq, "last_frame_at"):
        return True

    last_frame_at = getattr(vq, "last_frame_at", None)
    if last_frame_at is not None and time.monotonic() - last_frame_at <= max_age_sec:
        return True

    if hasattr(vq, "await_recent_frame"):
        vq.await_recent_frame(timeout=wait_sec)
        last_frame_at = getattr(vq, "last_frame_at", None)
        return last_frame_at is not None and time.monotonic() - last_frame_at <= max_age_sec

    deadline = time.monotonic() + wait_sec
    while time.monotonic() < deadline:
        last_frame_at = getattr(vq, "last_frame_at", None)
        if last_frame_at is not None and time.monotonic() - last_frame_at <= max_age_sec:
            return True
        time.sleep(0.1)
    return False


def _active_printer(cfg=None, printer_index=None):
    if cfg is None:
        config = app.config.get("config")
        if not config:
            return None
        with config.open() as opened_cfg:
            return _active_printer(opened_cfg, printer_index=printer_index)

    printers = getattr(cfg, "printers", None) or []
    if printer_index is None:
        printer_index = app.config.get("printer_index", 0)
    if printer_index < 0 or printer_index >= len(printers):
        return None
    return printers[printer_index]


def _resolve_camera_settings(cfg=None, printer_index=None):
    if cfg is None:
        config = app.config.get("config")
        if not config:
            return web.camera.resolve_camera_settings(None, printer_index or 0)
        with config.open() as opened_cfg:
            return _resolve_camera_settings(opened_cfg, printer_index=printer_index)

    if printer_index is None:
        printer_index = app.config.get("printer_index", 0)
    return web.camera.resolve_camera_settings(cfg, printer_index=printer_index)


def _camera_feature_available(cfg=None, printer_index=None):
    camera_settings = _resolve_camera_settings(cfg, printer_index=printer_index)
    return bool(camera_settings.get("feature_available"))


def _requested_printer_index(default=None):
    fallback = app.config.get("printer_index", 0) if default is None else default
    if not has_request_context():
        return fallback
    raw = request.args.get("printer_index", default=fallback, type=int)
    try:
        printer_index = int(raw)
    except (TypeError, ValueError):
        return fallback

    config = app.config.get("config")
    if not config:
        return printer_index

    try:
        with config.open() as cfg:
            printers = getattr(cfg, "printers", []) or []
            if 0 <= printer_index < len(printers):
                return printer_index
    except Exception:
        pass
    return fallback


def _printer_video_supported(cfg=None, printer_index=None):
    active_index = app.config.get("printer_index", 0)
    if cfg is None and (printer_index is None or printer_index == active_index):
        override = app.config.get("video_supported")
        if override is not None:
            return bool(override)
    camera_settings = _resolve_camera_settings(cfg, printer_index=printer_index)
    return bool(camera_settings.get("printer_supported"))


def _printer_is_unsupported(cfg=None, printer_index=None):
    """Whether the printer at printer_index (default: active) is an unsupported model.

    Scoped per-printer so a blocked device (e.g. a eufyMake E1 mixed into the same
    Anker account) doesn't shadow requests for a different, fully-supported printer.
    """
    active_index = app.config.get("printer_index", 0)
    if cfg is None and (printer_index is None or printer_index == active_index):
        override = app.config.get("unsupported_device")
        if override is not None:
            return bool(override)

    if cfg is None:
        config = app.config.get("config")
        if not config:
            return False
        with config.open() as opened_cfg:
            return _printer_is_unsupported(opened_cfg, printer_index=printer_index)

    idx = _service_printer_index(printer_index)
    printers = getattr(cfg, "printers", []) or []
    if 0 <= idx < len(printers):
        return printers[idx].model in UNSUPPORTED_PRINTERS
    return False


def _get_pppp_probe_state(printer_index=None, create=True):
    printer_index = 0 if printer_index is None else int(printer_index)
    probe = getattr(app, "pppp_probe", None)
    if not isinstance(probe, dict):
        probe = {}
        app.pppp_probe = probe

    # Backward compatibility for older flat probe dicts used in lightweight tests.
    if "per_printer" not in probe:
        if printer_index == 0:
            for key, value in _default_pppp_probe_state().items():
                probe.setdefault(key, value)
            return probe
        per_printer = {0: probe}
        app.pppp_probe = {"per_printer": per_printer}
        probe = app.pppp_probe

    per_printer = probe.setdefault("per_printer", {})
    if printer_index not in per_printer and create:
        per_printer[printer_index] = _default_pppp_probe_state()
    return per_printer.get(printer_index)


def _build_runtime_state_payload(mqtt, cfg=None, printer_index=None):
    state = mqtt.get_state() if mqtt else {}
    payload = dict(state)
    payload["camera"] = web.camera.runtime_camera_state(
        _resolve_camera_settings(cfg, printer_index=printer_index)
    )
    return payload


# An absolute Windows path (drive letter or UNC) with none of cmd.exe's special characters:
# the value is expanded inside a .bat file, so &, |, <, >, ^, (, ), !, %, " or a control
# character would let it run commands (SEC-07).
_WINDOWS_INSTALL_DIR_RE = re.compile(r'^(?:[A-Za-z]:\\|\\\\[^\\/:*?"<>|&^()!%\x00-\x1f]+\\)[^"&|<>^()!%\x00-\x1f]*$')


def _build_windows_launcher_bat(install_dir):
    install_dir = str(install_dir or "").strip()
    if not install_dir:
        raise ValueError("Install directory is required.")
    if not _WINDOWS_INSTALL_DIR_RE.fullmatch(install_dir):
        raise ValueError(
            'Install directory must be an absolute Windows path (for example C:\\ankerctl) '
            'without any of these characters: " & | < > ^ ( ) ! %'
        )

    lines = [
        "@echo off",
        "setlocal",
        f'set "ANKERCTL_DIR={install_dir}"',
        'cd /d "%ANKERCTL_DIR%" || (',
        '    echo Could not open the Ankerctl folder:',
        '    echo "%ANKERCTL_DIR%"',
        "    pause",
        "    exit /b 1",
        ")",
        "echo Starting ankerctl web server...",
        "where py >nul 2>&1",
        "if %errorlevel%==0 (",
        "    py .\\ankerctl.py webserver run",
        ") else (",
        "    python .\\ankerctl.py webserver run",
        ")",
        "echo.",
        "echo ankerctl exited.",
        "pause",
    ]
    return "\r\n".join(lines) + "\r\n"


def _configure_request_limits(flask_app, env=None):
    # Keep large GCode uploads configurable, but bound multipart metadata more
    # tightly. These form limits apply to multipart parsing, not the file size.
    max_upload_mb = _env_int("UPLOAD_MAX_MB", 512, env=env)
    max_form_memory_kb = _env_int("UPLOAD_MAX_FORM_MEMORY_KB", 512, env=env)
    max_form_parts = _env_int("UPLOAD_MAX_FORM_PARTS", 20, env=env)

    flask_app.config["MAX_CONTENT_LENGTH"] = max_upload_mb * 1024 * 1024
    flask_app.config["MAX_FORM_MEMORY_SIZE"] = max_form_memory_kb * 1024
    flask_app.config["MAX_FORM_PARTS"] = max_form_parts


_configure_request_limits(app)


def _get_console_log_buffer():
    buffer = getattr(app, "console_log_buffer", None)
    if buffer is None:
        max_lines = _env_int("ANKERCTL_CONSOLE_BUFFER_LINES", 2000, min_value=100)
        buffer = _ConsoleLogBuffer(max_lines=max_lines)
        app.console_log_buffer = buffer

    root = logging.getLogger()
    for handler in root.handlers:
        if getattr(handler, "_ankerctl_console_buffer_handler", False):
            if getattr(handler, "buffer", None) is not buffer:
                buffer = handler.buffer
                app.console_log_buffer = buffer
            return buffer

    if not root.handlers:
        return buffer

    handler = _ConsoleLogBufferHandler(buffer)
    handler.setFormatter(_ConsoleLogFormatter())
    root.addHandler(handler)
    return buffer


def _get_printer_alert_buffer():
    buffer = getattr(app, "printer_alert_buffer", None)
    if buffer is None:
        max_entries = _env_int("ANKERCTL_PRINTER_ALERT_BUFFER_SIZE", 100, min_value=10)
        buffer = _PrinterAlertBuffer(max_entries=max_entries)
        app.printer_alert_buffer = buffer
    return buffer


def _record_printer_alert(
    *,
    printer_index,
    printer_name,
    alert_type,
    title,
    message,
    level="warning",
    cooldown_sec=30,
):
    buffer = _get_printer_alert_buffer()
    return buffer.append(
        printer_index=printer_index,
        printer_name=printer_name,
        alert_type=alert_type,
        title=title,
        message=message,
        level=level,
        cooldown_sec=cooldown_sec,
    )

def _ensure_private_secret_file(path, nbytes=24):
    """Return the secret in ``path``, creating it 0600 from the first byte if missing (SEC-16).

    An existing file with looser permissions is tightened to 0600.
    """
    path = Path(path)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        if stat.S_IMODE(os.stat(path).st_mode) != 0o600:
            os.chmod(path, 0o600)
    else:
        with os.fdopen(fd, "w") as fh:
            fh.write(token(nbytes))
    return path.read_text().strip()


def _env_bool(env, name):
    """Parse a boolean environment value case-insensitively; None if unset or unrecognised."""
    value = env.get(name)
    if value is None:
        return None
    value = value.strip().lower()
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off", ""):
        return False
    return None


def _configure_proxy_and_cookies(flask_app, env):
    """Reverse-proxy support and the session cookie's Secure flag (FEAT-03, SEC-09).

    ANKERCTL_TRUST_PROXY=true trusts one proxy hop (X-Forwarded-For/Proto/Host), which is right
    only when ankerctl is reachable solely through that proxy (the reference deployment binds
    127.0.0.1 behind Caddy). The Secure flag then defaults on; FLASK_SESSION_COOKIE_SECURE or
    SESSION_COOKIE_SECURE override it, parsed as booleans (Flask's own env loading ignored
    "True" and stored strings).
    """
    trust_proxy = bool(_env_bool(env, "ANKERCTL_TRUST_PROXY"))
    flask_app.config["TRUST_PROXY"] = trust_proxy
    if trust_proxy:
        from werkzeug.middleware.proxy_fix import ProxyFix

        flask_app.wsgi_app = ProxyFix(flask_app.wsgi_app, x_for=1, x_proto=1, x_host=1)
    secure = _env_bool(env, "FLASK_SESSION_COOKIE_SECURE")
    if secure is None:
        secure = _env_bool(env, "SESSION_COOKIE_SECURE")
    flask_app.config["SESSION_COOKIE_SECURE"] = trust_proxy if secure is None else secure


# Session cookie security
_configure_proxy_and_cookies(app, os.environ)
app.config['SESSION_COOKIE_SAMESITE'] = 'Strict'
app.config['SESSION_COOKIE_HTTPONLY'] = True
def _configure_session_lifetime(flask_app, env):
    """A logged-in browser stays logged in for a year (renewed on every request) unless
    FLASK_PERMANENT_SESSION_LIFETIME gives a positive number of seconds.

    from_prefixed_env() kept an empty or non-numeric value as a string, and Flask then failed
    on every request that set the session cookie; such values fall back to the default.
    """
    from datetime import timedelta as _timedelta

    lifetime = _timedelta(days=365)
    raw = env.get("FLASK_PERMANENT_SESSION_LIFETIME")
    if raw is not None:
        try:
            seconds = int(str(raw).strip())
        except ValueError:
            seconds = 0
        if seconds > 0:
            lifetime = _timedelta(seconds=seconds)
        else:
            log.warning("FLASK_PERMANENT_SESSION_LIFETIME must be a positive number of seconds; "
                        "using 365 days")
    flask_app.config['PERMANENT_SESSION_LIFETIME'] = lifetime


_configure_session_lifetime(app, os.environ)


def _mark_session_authenticated():
    """Record a successful login in a persistent session cookie.

    Without ``session.permanent`` Flask issues a browser-session cookie, so the
    API-key login is lost whenever the browser closes and every write then fails
    with 401. The lifetime is PERMANENT_SESSION_LIFETIME, set above.

    The session also records a fingerprint of the API key in force, so changing
    the key logs out every browser that authenticated with the old one.
    """
    session.clear()  # a sign-in starts a fresh session: nothing planted earlier survives it
    session.permanent = True
    session["authenticated"] = True
    session["api_key_fp"] = _api_key_fingerprint(app.config.get("api_key"))


_INTERNAL_VIDEO_HEADER = "X-Ankerctl-Internal-Video"


def _internal_video_header():
    """Header line internal ffmpeg readers send to /video (SEC-08).

    A random per-process token, accepted only by /video, so internal processes never carry the
    API key in their argv (readable by any local user in /proc/<pid>/cmdline).
    """
    token = app.config.get("internal_video_token")
    if not token:
        token = app.config.setdefault("internal_video_token", secrets.token_urlsafe(32))
    return f"{_INTERNAL_VIDEO_HEADER}: {token}\r\n"  # ffmpeg -headers lines end in CRLF


# Read-only camera endpoints a camera token opens (SEC-08). Home Assistant's MJPEG camera can
# only authenticate through its URL, and that URL is visible to everyone who can see the HA
# integration, so it carries this token rather than the API key.
_CAMERA_TOKEN_PATHS = frozenset({"/api/camera/stream", "/api/camera/frame", "/api/snapshot", "/video"})


def _camera_token_valid(supplied):
    expected = app.config.get("camera_token")
    return bool(expected and supplied and secrets.compare_digest(supplied, expected))


def _camera_token_allows(req):
    if req.method not in ("GET", "HEAD") or req.path not in _CAMERA_TOKEN_PATHS:
        return False
    # A snapshot saved to the gallery writes to disk: that needs the API key.
    return not (req.path == "/api/snapshot" and _truthy_query_flag(req.args.get("save")))


def _is_internal_video_request():
    token = app.config.get("internal_video_token")
    supplied = request.headers.get(_INTERNAL_VIDEO_HEADER, "")
    return bool(token and supplied and secrets.compare_digest(supplied, token))


def _internal_error(exc, context="Internal error"):
    """Log ``exc`` with a reference id and return a generic 500 body (SEC-17).

    Exception text can carry file paths and library internals; the client gets the context
    and the reference, the log gets the details.
    """
    ref = secrets.token_hex(4)
    log.error("%s [ref %s]: %s", context, ref, exc, exc_info=exc)
    return {"error": f"{context} (ref {ref}); see the server log."}, 500


def _api_key_fingerprint(api_key):
    """HMAC-SHA256 of the API key under the Flask secret, truncated to 128 bits.

    Flask session cookies are signed, not encrypted, so they must never carry
    the key itself; a keyed hash also cannot be checked offline against guesses.
    """
    secret = app.secret_key
    if isinstance(secret, str):
        secret = secret.encode("utf-8")
    # A domain label keeps this MAC distinct from any other use of the Flask secret (SEC-17).
    message = b"ankerctl-api-key-fp-v1:" + (api_key or "").encode("utf-8")
    return hmac.new(secret, message, hashlib.sha256).hexdigest()[:32]


def _session_is_authenticated():
    """True only for a session authenticated under the currently configured API key."""
    if not session.get("authenticated"):
        return False
    stored = session.get("api_key_fp")
    if not isinstance(stored, str) or not stored:
        return False
    return hmac.compare_digest(stored, _api_key_fingerprint(app.config.get("api_key")))

app.record_printer_alert = _record_printer_alert

# Resolve log directory once: honour env var, fall back to None on bare metal
_log_dir = os.getenv("ANKERCTL_LOG_DIR") or ("/logs" if os.path.isdir("/logs") else None)

# Ping/pong keepalive: without it, half-open clients (laptop sleep, network
# partition) leave zombie WS threads and service queue taps alive indefinitely.
app.config["SOCK_SERVER_OPTIONS"] = {"ping_interval": 25}
sock = Sock(app)

PRINTERS_WITHOUT_CAMERA = sorted(web.camera.PRINTERS_WITHOUT_CAMERA)

# Devices that must never be controlled — not 3D printers (e.g. UV printers).
# When the active printer matches one of these model codes, all services are
# suppressed and printer-control API endpoints return 503.
UNSUPPORTED_PRINTERS = ["V8260"]

MQTT_SERVICE_PREFIX = "mqttqueue:"
LEGACY_MQTT_SERVICE_NAME = "mqttqueue"
VIDEO_SERVICE_PREFIX = "videoqueue:"
LEGACY_VIDEO_SERVICE_NAME = "videoqueue"
PPPP_SERVICE_PREFIX = "pppp:"
LEGACY_PPPP_SERVICE_NAME = "pppp"


def _service_printer_index(printer_index=None):
    if printer_index is None:
        printer_index = app.config.get("printer_index", 0)
    if printer_index is None:
        return 0
    try:
        return int(printer_index)
    except (TypeError, ValueError):
        return 0


def mqtt_service_name(printer_index=None):
    printer_index = _service_printer_index(printer_index)
    return f"{MQTT_SERVICE_PREFIX}{printer_index}"


def _mqtt_service_candidates(printer_index=None):
    resolved_index = _service_printer_index(printer_index)
    current = mqtt_service_name(resolved_index)
    candidates = [current]
    use_legacy_fallback = resolved_index == 0

    svcs = getattr(app.svc, "svcs", None)
    if isinstance(svcs, dict):
        if (
            use_legacy_fallback
            and LEGACY_MQTT_SERVICE_NAME in svcs
            and LEGACY_MQTT_SERVICE_NAME not in candidates
        ):
            candidates.append(LEGACY_MQTT_SERVICE_NAME)
        return candidates

    # Minimal test doubles often expose a single legacy mqttqueue service.
    if use_legacy_fallback and current == f"{MQTT_SERVICE_PREFIX}0":
        candidates.insert(0, LEGACY_MQTT_SERVICE_NAME)
    return candidates


def video_service_name(printer_index=None):
    printer_index = _service_printer_index(printer_index)
    return f"{VIDEO_SERVICE_PREFIX}{printer_index}"


def _video_service_candidates(printer_index=None):
    resolved_index = _service_printer_index(printer_index)
    current = video_service_name(resolved_index)
    candidates = [current]
    use_legacy_fallback = resolved_index == 0

    svcs = getattr(app.svc, "svcs", None)
    if isinstance(svcs, dict):
        if (
            use_legacy_fallback
            and LEGACY_VIDEO_SERVICE_NAME in svcs
            and LEGACY_VIDEO_SERVICE_NAME not in candidates
        ):
            candidates.append(LEGACY_VIDEO_SERVICE_NAME)
        return candidates

    if use_legacy_fallback and current == f"{VIDEO_SERVICE_PREFIX}0":
        candidates.append(LEGACY_VIDEO_SERVICE_NAME)
    return candidates


def pppp_service_name(printer_index=None):
    printer_index = _service_printer_index(printer_index)
    return f"{PPPP_SERVICE_PREFIX}{printer_index}"


def _pppp_service_candidates(printer_index=None):
    resolved_index = _service_printer_index(printer_index)
    current = pppp_service_name(resolved_index)
    candidates = [current]
    use_legacy_fallback = resolved_index == 0

    svcs = getattr(app.svc, "svcs", None)
    if isinstance(svcs, dict):
        if (
            use_legacy_fallback
            and LEGACY_PPPP_SERVICE_NAME in svcs
            and LEGACY_PPPP_SERVICE_NAME not in candidates
        ):
            candidates.append(LEGACY_PPPP_SERVICE_NAME)
        return candidates

    if use_legacy_fallback and current == f"{PPPP_SERVICE_PREFIX}0":
        candidates.append(LEGACY_PPPP_SERVICE_NAME)
    return candidates


# How long a web request waits for the MQTT service to become ready. Without a deadline a
# request hangs for as long as the broker is unreachable (issue #133); 503 is the honest answer.
MQTT_REQUEST_WAIT_SEC = 5.0

_REQUEST_DEFAULT = object()


@contextmanager
def borrow_mqtt(printer_index=None, timeout=_REQUEST_DEFAULT):
    """Borrow the printer's MQTT service.

    Inside a web request the wait for readiness is bounded by MQTT_REQUEST_WAIT_SEC and ends
    in ServiceUnavailableError (turned into a 503 by the error handler below); background
    callers keep waiting as before unless they pass a timeout.
    """
    if timeout is _REQUEST_DEFAULT:
        timeout = MQTT_REQUEST_WAIT_SEC if has_request_context() else None
    last_error = None
    for name in _mqtt_service_candidates(printer_index):
        try:
            borrowed = app.svc.borrow(name) if timeout is None else app.svc.borrow(name, timeout=timeout)
            with borrowed as mqtt:
                if mqtt is None:
                    continue
                yield mqtt
                return
        except (AssertionError, KeyError, AttributeError) as err:
            last_error = err
            continue
    if last_error is not None:
        raise last_error
    yield None


@app.errorhandler(ServiceUnavailableError)
def _service_unavailable(err):
    log.warning(f"Request needed a service that is not ready: {err}")
    return {
        "error": "The printer's MQTT connection is not available right now, so status and "
        "controls cannot be used. ankerctl keeps reconnecting; try again shortly."
    }, 503


@contextmanager
def borrow_pppp(printer_index=None, ready=True):
    last_error = None
    for name in _pppp_service_candidates(printer_index):
        pppp = None
        try:
            pppp = app.svc.get(name, ready=ready)
            if pppp is None:
                app.svc.put(name)
                continue
            try:
                yield pppp
            finally:
                app.svc.put(name, pppp)
            return
        except (AssertionError, KeyError, AttributeError) as err:
            last_error = err
            continue
    if last_error is not None:
        raise last_error
    raise RuntimeError("No pppp service candidates available")


def _ws_connected(sock):
    """keep_streaming callback for app.svc.stream(): False once the client left."""
    return lambda: bool(getattr(sock, "connected", True))


def stream_mqtt(printer_index=None, maxsize=0, keep_streaming=None):
    last_error = None
    for name in _mqtt_service_candidates(printer_index):
        try:
            if keep_streaming is not None:
                return app.svc.stream(name, maxsize=maxsize, keep_streaming=keep_streaming)
            return app.svc.stream(name, maxsize=maxsize)
        except (AssertionError, KeyError, AttributeError) as err:
            last_error = err
            continue
    if last_error is not None:
        raise last_error
    return iter(())


def get_mqtt_service(printer_index=None):
    svcs = getattr(app.svc, "svcs", None)
    if isinstance(svcs, dict):
        for name in _mqtt_service_candidates(printer_index):
            if name in svcs:
                return svcs.get(name)
        return None
    return getattr(app.svc, "_mqtt", None)


@contextmanager
def borrow_videoqueue(printer_index=None):
    last_error = None
    for name in _video_service_candidates(printer_index):
        try:
            with app.svc.borrow(name) as videoqueue:
                if videoqueue is None:
                    continue
                yield videoqueue
                return
        except (AssertionError, KeyError, AttributeError) as err:
            last_error = err
            continue
    if last_error is not None:
        raise last_error
    raise RuntimeError("No videoqueue service candidates available")


def stream_videoqueue(printer_index=None, maxsize=0, keep_streaming=None):
    ordered_names = [resolve_video_service_name(printer_index)]
    ordered_names.extend(
        name for name in _video_service_candidates(printer_index)
        if name not in ordered_names
    )
    last_error = None
    for name in ordered_names:
        try:
            if keep_streaming is not None:
                return app.svc.stream(name, maxsize=maxsize, keep_streaming=keep_streaming)
            return app.svc.stream(name, maxsize=maxsize)
        except (AssertionError, KeyError, AttributeError) as err:
            last_error = err
            continue
    if last_error is not None:
        raise last_error
    return iter(())


def get_video_service(printer_index=None):
    svcs = getattr(app.svc, "svcs", None)
    if isinstance(svcs, dict):
        for name in _video_service_candidates(printer_index):
            if name in svcs:
                return svcs.get(name)
        return None
    return getattr(app.svc, "_videoqueue", None)


def get_pppp_service(printer_index=None):
    svcs = getattr(app.svc, "svcs", None)
    if isinstance(svcs, dict):
        for name in _pppp_service_candidates(printer_index):
            if name in svcs:
                return svcs.get(name)
        return None
    return getattr(app.svc, "_pppp", None)


def _send_pppp_light_state(pppp, light):
    pppp.api_command(P2PSubCmdType.LIGHT_STATE_SWITCH, data={"open": bool(light)})
    log.info("%s: light %s", getattr(pppp, "name", "PPPPService"), "on" if light else "off")
    return True


def _await_pppp_connected(pppp, timeout=8.0):
    if getattr(pppp, "connected", False):
        return True
    if hasattr(pppp, "await_connected"):
        return pppp.await_connected(timeout=max(0.1, float(timeout)))
    deadline = time.monotonic() + max(0.1, float(timeout))
    while time.monotonic() < deadline:
        if getattr(pppp, "connected", False):
            return True
        if not getattr(pppp, "running", True):
            return False
        time.sleep(0.1)
    return bool(getattr(pppp, "connected", False))


def _call_videoqueue_light_state(vq, light):
    result = vq.api_light_state(bool(light))
    return True if result is None else bool(result)


def _send_light_via_videoqueue_session(vq, light, printer_index=None, timeout=10.0):
    if vq is None or not hasattr(vq, "api_light_state"):
        return False
    if not hasattr(vq, "set_light_control_enabled"):
        return _call_videoqueue_light_state(vq, light)

    previous_light_control = bool(getattr(vq, "light_control_enabled", False))
    borrowed = None
    last_error = None
    try:
        vq.set_light_control_enabled(True)
        with borrow_videoqueue(printer_index) as borrowed:
            deadline = time.monotonic() + max(0.5, float(timeout))
            while time.monotonic() < deadline:
                try:
                    if _call_videoqueue_light_state(borrowed, light):
                        # Give the async PPPP send a moment before releasing a
                        # temporary light-control session.
                        time.sleep(0.3)
                        return True
                except Exception as exc:
                    last_error = exc
                time.sleep(0.2)
    finally:
        target = borrowed if borrowed is not None else vq
        try:
            target.set_light_control_enabled(previous_light_control)
        except Exception:
            pass

    if last_error is not None:
        log.warning("Printer light command via VideoQueue failed: %s", last_error)
    else:
        log.warning("Printer light command via VideoQueue timed out")
    return False


def set_printer_light_state(light, printer_index=None):
    light = bool(light)
    vq = get_video_service(printer_index)
    if vq is not None:
        try:
            vq.saved_light_state = light
        except Exception:
            pass
        active_pppp = getattr(vq, "pppp", None)
        if active_pppp is not None and getattr(active_pppp, "connected", False):
            try:
                if _call_videoqueue_light_state(vq, light):
                    return True
            except Exception as exc:
                log.debug("VideoQueue light command failed; trying a light-control session: %s", exc)
        if _send_light_via_videoqueue_session(vq, light, printer_index):
            return True

    pppp = get_pppp_service(printer_index)
    if pppp is not None and getattr(pppp, "connected", False):
        try:
            return _send_pppp_light_state(pppp, light)
        except Exception as exc:
            log.warning("Failed to set printer light via active PPPP service: %s", exc)

    try:
        with borrow_pppp(printer_index, ready=False) as pppp:
            if not _await_pppp_connected(pppp):
                log.warning("Printer light command skipped: PPPP did not connect in time")
                return False
            return _send_pppp_light_state(pppp, light)
    except (AssertionError, AttributeError, KeyError, RuntimeError):
        # Older test doubles and very old service managers may expose only
        # videoqueue. Keep that compatibility path for tests/legacy services.
        if vq is not None:
            try:
                return _call_videoqueue_light_state(vq, light)
            except Exception:
                pass
        try:
            with borrow_videoqueue(printer_index) as vq:
                return _call_videoqueue_light_state(vq, light)
        except Exception as exc:
            log.warning("Failed to set printer light via fallback VideoQueue path: %s", exc)
            return False
    except Exception as exc:
        log.warning("Failed to set printer light via PPPP service: %s", exc)
        return False


def resolve_video_service_name(printer_index=None):
    svcs = getattr(app.svc, "svcs", None)
    resolved_index = _service_printer_index(printer_index)
    candidates = _video_service_candidates(printer_index)
    if isinstance(svcs, dict):
        for name in candidates:
            if name in svcs:
                return name
    if resolved_index == 0:
        return LEGACY_VIDEO_SERVICE_NAME
    return candidates[0]


def resolve_pppp_service_name(printer_index=None):
    svcs = getattr(app.svc, "svcs", None)
    resolved_index = _service_printer_index(printer_index)
    candidates = _pppp_service_candidates(printer_index)
    if isinstance(svcs, dict):
        for name in candidates:
            if name in svcs:
                return name
    if resolved_index == 0:
        return LEGACY_PPPP_SERVICE_NAME
    return candidates[0]


def iter_mqtt_services():
    svcs = getattr(app.svc, "svcs", None)
    if isinstance(svcs, dict):
        for name, svc in svcs.items():
            if name == LEGACY_MQTT_SERVICE_NAME or name.startswith(MQTT_SERVICE_PREFIX):
                yield name, svc
        return

    # Fall back to a single borrowed service for lightweight test doubles.
    with borrow_mqtt() as mqtt:
        if mqtt is not None:
            yield _mqtt_service_candidates()[0], mqtt


def _stop_switchable_services():
    vq = get_video_service()
    if vq:
        vq.set_video_enabled(False)
        vq.stop()
        try:
            vq.await_stopped()
        except Exception as exc:
            log.debug(f"VideoQueue stop wait failed: {exc}")

    pppp = get_pppp_service()
    if pppp:
        pppp.stop()
        try:
            pppp.await_stopped()
        except Exception as exc:
            log.debug(f"PPPPService stop wait failed: {exc}")
        try:
            for name in _pppp_service_candidates():
                if getattr(app.svc, "svcs", None) and name in app.svc.svcs:
                    app.svc.unregister(name)
                    break
        except Exception as exc:
            log.debug(f"PPPPService unregister failed: {exc}")


def _deep_update(base, updates):
    if not isinstance(base, dict):
        base = {}
    if not isinstance(updates, dict):
        return base
    for key, value in updates.items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key] = _deep_update(base.get(key), value)
        else:
            base[key] = value
    return base


def _resolve_notifications(cfg):
    return merge_dict_defaults(getattr(cfg, "notifications", None), default_notifications_config())


def _resolve_apprise(cfg):
    notifications = _resolve_notifications(cfg)
    apprise = merge_dict_defaults(notifications.get("apprise"), default_apprise_config())
    progress = apprise.get("progress")
    if isinstance(progress, dict):
        progress.pop("max_value", None)
    return apprise


def _resolve_filament_service_settings(cfg):
    defaults = cli.model.default_filament_service_config()
    advanced_settings = _load_filament_swap_commands().get("settings") or {}
    for key in tuple(defaults):
        if key in advanced_settings:
            defaults[key] = advanced_settings[key]
    return merge_dict_defaults(
        getattr(cfg, "filament_service", None),
        defaults,
    )


FILAMENT_SERVICE_DEFAULT_LENGTH_MM = 40.0
FILAMENT_SERVICE_SWAP_PRIME_DEFAULT_LENGTH_MM = 10.0
FILAMENT_SERVICE_SWAP_UNLOAD_DEFAULT_LENGTH_MM = 40.0
FILAMENT_SERVICE_SWAP_LOAD_DEFAULT_LENGTH_MM = 120.0
FILAMENT_SERVICE_MAX_LENGTH_MM = 300.0
FILAMENT_SERVICE_FEEDRATE_MM_MIN = 240
FILAMENT_SERVICE_EXTRUDE_FEEDRATE_MM_MIN = 600
FILAMENT_SERVICE_RETRACT_FEEDRATE_MM_MIN = 2000
FILAMENT_SERVICE_SWAP_PRIME_FEEDRATE_MM_MIN = 240
FILAMENT_SERVICE_SWAP_UNLOAD_FEEDRATE_MM_MIN = FILAMENT_SERVICE_RETRACT_FEEDRATE_MM_MIN
FILAMENT_SERVICE_SWAP_LOAD_FEEDRATE_MM_MIN = 240
FILAMENT_SERVICE_SWAP_PARK_X_MM = 0.0
FILAMENT_SERVICE_SWAP_PARK_Y_MM = 230.0
FILAMENT_SERVICE_SWAP_Z_LIFT_MM = 50.0
FILAMENT_SERVICE_SWAP_PARK_FEEDRATE_MM_MIN = 3000
FILAMENT_SERVICE_SWAP_Z_FEEDRATE_MM_MIN = 600
FILAMENT_SERVICE_SWAP_HOME_READY_TEMP_C = env_int("FILAMENT_SWAP_HOME_READY_TEMP_C", 180)
FILAMENT_SERVICE_SWAP_HOME_SETTLE_S = env_float(
    "FILAMENT_SWAP_HOME_PAUSE_S",
    env_float("FILAMENT_SWAP_HOME_SETTLE_S", 70.0),
)
FILAMENT_SERVICE_SWAP_COOLDOWN_DELAY_S = env_float("FILAMENT_SWAP_COOLDOWN_DELAY_S", 0.75)
FILAMENT_SERVICE_SWAP_MOTION_SETTLE_S = env_float("FILAMENT_SWAP_MOTION_SETTLE_S", 1.0)
FILAMENT_SERVICE_SWAP_PARK_MIN_TRAVEL_MM = env_float("FILAMENT_SWAP_PARK_MIN_TRAVEL_MM", 250.0)
FILAMENT_SERVICE_SWAP_MAX_WAIT_S = 180.0
FILAMENT_SERVICE_TARGET_ACK_TIMEOUT_S = env_float("FILAMENT_SERVICE_TARGET_ACK_TIMEOUT_S", 3.0)
FILAMENT_SERVICE_HEAT_TIMEOUT_S = 240.0
FILAMENT_SERVICE_HEAT_POLL_S = 0.5
FILAMENT_SERVICE_HEAT_TOLERANCE_C = 5
FILAMENT_SERVICE_TEMP_MAX_AGE_S = env_float("FILAMENT_SERVICE_TEMP_MAX_AGE_S", 15.0)
FILAMENT_SERVICE_MANUAL_SWAP_DEFAULT_TEMP_C = 180
FILAMENT_SERVICE_MANUAL_SWAP_MIN_TEMP_C = 130
FILAMENT_SWAP_CANCEL_JOIN_TIMEOUT_S = 2.0
_FILAMENT_SWAP_RUNNING_PHASES = frozenset({
    "homing",
    "heating_unload",
    "priming_unload",
    "unloading",
    "heating_load",
    "loading",
    "cooling_down",
})
FILAMENT_SWAP_ADVANCED_CONFIG_NAME = "filament_swap_commands"
FILAMENT_SWAP_ADVANCED_CONFIG_DEFAULT = {
    "version": 1,
    "description": (
        "Advanced filament swap command templates and default settings. Edit only "
        "if you know your printer accepts the replacement G-code. Restart is not required."
    ),
    "settings": {
        "allow_legacy_swap": False,
        "manual_swap_preheat_temp_c": FILAMENT_SERVICE_MANUAL_SWAP_DEFAULT_TEMP_C,
        "quick_move_length_mm": FILAMENT_SERVICE_DEFAULT_LENGTH_MM,
        "swap_prime_length_mm": FILAMENT_SERVICE_SWAP_PRIME_DEFAULT_LENGTH_MM,
        "swap_unload_length_mm": FILAMENT_SERVICE_SWAP_UNLOAD_DEFAULT_LENGTH_MM,
        "swap_load_length_mm": FILAMENT_SERVICE_SWAP_LOAD_DEFAULT_LENGTH_MM,
        "swap_home_pause_s": FILAMENT_SERVICE_SWAP_HOME_SETTLE_S,
        "swap_home_ready_temp_c": FILAMENT_SERVICE_SWAP_HOME_READY_TEMP_C,
        "swap_z_lift_mm": FILAMENT_SERVICE_SWAP_Z_LIFT_MM,
        "swap_z_feedrate_mm_min": FILAMENT_SERVICE_SWAP_Z_FEEDRATE_MM_MIN,
        "swap_prime_feedrate_mm_min": FILAMENT_SERVICE_SWAP_PRIME_FEEDRATE_MM_MIN,
        "swap_unload_feedrate_mm_min": FILAMENT_SERVICE_SWAP_UNLOAD_FEEDRATE_MM_MIN,
        "swap_load_feedrate_mm_min": FILAMENT_SERVICE_SWAP_LOAD_FEEDRATE_MM_MIN,
        "swap_cooldown_delay_s": FILAMENT_SERVICE_SWAP_COOLDOWN_DELAY_S,
    },
    "commands": {
        "set_nozzle_temp": "M104 S{temp_c}",
        "cooldown_nozzle": "M104 S0",
        "home_all": "native:home_z",
        "relative_mode": "G91",
        "z_lift": "G1 Z{z_lift_mm} F{z_feedrate}",
        "wait_for_moves": "M400",
        "absolute_mode": "G90",
        "prime": "M83\nG1 E{prime_length_mm} F{prime_feedrate}\nM400\nM82",
        "unload": "M83\nG1 E-{unload_length_mm} F{unload_feedrate}\nM400\nM82",
        "load": "M83\nG1 E{load_length_mm} F{load_feedrate}\nM400\nM82",
    },
    "available_variables": {
        "set_nozzle_temp": ["temp_c"],
        "z_lift": ["z_lift_mm", "z_feedrate"],
        "prime": ["prime_length_mm", "prime_feedrate"],
        "unload": ["unload_length_mm", "unload_feedrate"],
        "load": ["load_length_mm", "load_feedrate"],
    },
}
Z_OFFSET_STEP_MM = 0.01
Z_OFFSET_REFRESH_TIMEOUT_S = 5.0
Z_OFFSET_CONFIRM_TIMEOUT_S = 8.0
# No documented safe range exists; +/-2mm is a conservative bound that still
# covers any realistic first-layer correction while preventing bed crashes.
Z_OFFSET_MIN_MM = -2.0
Z_OFFSET_MAX_MM = 2.0
GCODE_CONSOLE_MAX_LINES = 200


def _printer_sn(cfg, printer_index):
    printers = getattr(cfg, "printers", None) or []
    if not (0 <= printer_index < len(printers)):
        return None
    return getattr(printers[printer_index], "sn", None)


def _hotend_all_metal_enabled(cfg, printer_index):
    printer_sn = _printer_sn(cfg, printer_index)
    if not printer_sn:
        return False
    fs_config = merge_dict_defaults(
        getattr(cfg, "filament_service", None), cli.model.default_filament_service_config()
    )
    per_printer = fs_config.get("per_printer")
    if not isinstance(per_printer, dict):
        return False
    entry = per_printer.get(printer_sn)
    return bool(entry.get("all_metal_hotend")) if isinstance(entry, dict) else False


def _hotend_nozzle_max_c(cfg=None, printer_index=None):
    """Return the nozzle temperature ceiling for the given printer's hotend.

    260C for the stock hotend, 300C if the printer's all_metal_hotend
    per-printer setting is enabled or the model ships with an all-metal
    hotend (M5C). Falls back to the standard (lower, safer) ceiling if the
    printer/config can't be resolved.
    """
    printer_index = _service_printer_index(printer_index)

    def _resolve(cfg):
        if not cfg:
            return cli.model.HOTEND_STANDARD_NOZZLE_MAX_C
        if _hotend_all_metal_enabled(cfg, printer_index):
            return cli.model.HOTEND_ALL_METAL_NOZZLE_MAX_C
        printers = getattr(cfg, "printers", None) or []
        if 0 <= printer_index < len(printers) and getattr(
            printers[printer_index], "model", None
        ) in cli.model.ALL_METAL_HOTEND_MODELS:
            return cli.model.HOTEND_ALL_METAL_NOZZLE_MAX_C
        return cli.model.HOTEND_STANDARD_NOZZLE_MAX_C

    if cfg is not None:
        return _resolve(cfg)
    config = app.config.get("config")
    if not config:
        return cli.model.HOTEND_STANDARD_NOZZLE_MAX_C
    with config.open() as opened_cfg:
        return _resolve(opened_cfg)


def _filament_service_temp(profile, printer_index=None):
    temp = (
        profile.get("nozzle_temp_other_layer")
        or profile.get("nozzle_temp_first_layer")
        or profile.get("nozzle_temp")
        or 0
    )
    try:
        temp = int(temp)
    except (TypeError, ValueError):
        temp = 0
    if temp <= 0:
        raise ValueError("Filament profile has no usable nozzle temperature")
    return max(0, min(temp, _hotend_nozzle_max_c(printer_index=printer_index)))


def _filament_service_bool(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"true", "1", "yes", "on"}
    return bool(value)


def _filament_service_length(payload, key):
    raw = payload.get(key, FILAMENT_SERVICE_DEFAULT_LENGTH_MM)
    try:
        length_mm = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")
    if length_mm <= 0:
        raise ValueError(f"{key} must be greater than 0")
    if length_mm > FILAMENT_SERVICE_MAX_LENGTH_MM:
        raise ValueError(f"{key} must be <= {FILAMENT_SERVICE_MAX_LENGTH_MM:g}")
    return round(length_mm, 2)


def _filament_service_setting_length(settings, key, default=FILAMENT_SERVICE_DEFAULT_LENGTH_MM):
    try:
        return _filament_service_length({key: settings.get(key, default)}, key)
    except (AttributeError, ValueError):
        return round(default, 2)


def _filament_service_seconds(payload, key, default=FILAMENT_SERVICE_SWAP_HOME_SETTLE_S):
    raw = payload.get(key, default)
    try:
        seconds = float(raw)
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")
    if not math.isfinite(seconds):
        raise ValueError(f"{key} must be a finite number")
    if seconds < 0:
        raise ValueError(f"{key} must be >= 0")
    if seconds > FILAMENT_SERVICE_SWAP_MAX_WAIT_S:
        raise ValueError(f"{key} must be <= {FILAMENT_SERVICE_SWAP_MAX_WAIT_S:g}")
    return round(seconds, 2)


def _filament_service_setting_seconds(settings, key, default=FILAMENT_SERVICE_SWAP_HOME_SETTLE_S):
    try:
        return _filament_service_seconds({key: settings.get(key, default)}, key, default=default)
    except (AttributeError, ValueError):
        return round(default, 2)


def _normalize_filament_service_settings(settings, printer_index=None, cfg=None):
    normalized = dict(settings or {})
    normalized["allow_legacy_swap"] = _filament_service_bool(normalized.get("allow_legacy_swap"))
    normalized["manual_swap_preheat_temp_c"] = _filament_service_manual_swap_temp(
        normalized, printer_index=printer_index, cfg=cfg
    )
    normalized["quick_move_length_mm"] = _filament_service_setting_length(normalized, "quick_move_length_mm")
    normalized["swap_prime_length_mm"] = _filament_service_setting_length(
        normalized,
        "swap_prime_length_mm",
        FILAMENT_SERVICE_SWAP_PRIME_DEFAULT_LENGTH_MM,
    )
    normalized["swap_unload_length_mm"] = _filament_service_setting_length(
        normalized,
        "swap_unload_length_mm",
        FILAMENT_SERVICE_SWAP_UNLOAD_DEFAULT_LENGTH_MM,
    )
    normalized["swap_load_length_mm"] = _filament_service_setting_length(
        normalized,
        "swap_load_length_mm",
        FILAMENT_SERVICE_SWAP_LOAD_DEFAULT_LENGTH_MM,
    )
    normalized["swap_home_pause_s"] = _filament_service_setting_seconds(
        normalized,
        "swap_home_pause_s",
        FILAMENT_SERVICE_SWAP_HOME_SETTLE_S,
    )
    return normalized


def _filament_service_profile(payload, key):
    try:
        profile_id = int(payload.get(key))
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be an integer")
    profile = app.filaments.get(profile_id)
    if profile is None:
        raise LookupError(f"Filament profile {profile_id} not found")
    return profile


def _format_extrusion_mm(length_mm):
    text = f"{length_mm:.2f}".rstrip("0").rstrip(".")
    return text or "0"


def _filament_swap_advanced_config_path(config_manager=None):
    config_manager = config_manager or app.config.get("config")
    if not config_manager:
        return None
    config_path = getattr(config_manager, "config_path", None)
    if callable(config_path):
        return Path(config_path(FILAMENT_SWAP_ADVANCED_CONFIG_NAME))
    config_root = getattr(config_manager, "config_root", None)
    if config_root:
        return Path(config_root) / f"{FILAMENT_SWAP_ADVANCED_CONFIG_NAME}.json"
    return None


def _default_filament_swap_commands():
    return json.loads(json.dumps(FILAMENT_SWAP_ADVANCED_CONFIG_DEFAULT))


def _coerce_filament_swap_command(value):
    if isinstance(value, list):
        return "\n".join(str(item) for item in value if str(item).strip())
    return str(value or "")


def _coerce_filament_swap_setting(value, default):
    if isinstance(default, bool):
        return _filament_service_bool(value)
    if isinstance(default, int) and not isinstance(default, bool):
        return int(float(value))
    if isinstance(default, float):
        return float(value)
    return value


def _merge_filament_swap_advanced_config(loaded):
    defaults = _default_filament_swap_commands()
    if not isinstance(loaded, dict):
        return defaults, True

    merged = dict(loaded)
    changed = False
    for key, value in defaults.items():
        if key not in merged:
            merged[key] = value
            changed = True

    commands = dict(defaults.get("commands") or {})
    user_commands = loaded.get("commands") or {}
    if isinstance(user_commands, dict):
        for key, value in user_commands.items():
            coerced = _coerce_filament_swap_command(value)
            if key == "home_all" and coerced.strip().lower() in {"native:home_all", "native:all", "native:home_all "}:
                coerced = "native:home_z"
                changed = True
            commands[str(key)] = coerced
    else:
        changed = True
    if merged.get("commands") != commands:
        changed = True
    merged["commands"] = commands

    settings = dict(defaults.get("settings") or {})
    user_settings = loaded.get("settings") or {}
    if isinstance(user_settings, dict):
        for key, value in user_settings.items():
            key = str(key)
            if key in settings:
                try:
                    settings[key] = _coerce_filament_swap_setting(value, settings[key])
                except (TypeError, ValueError):
                    log.warning("Invalid filament swap advanced setting '%s'; using default", key)
                    changed = True
            else:
                settings[key] = value
    else:
        changed = True
    if merged.get("settings") != settings:
        changed = True
    merged["settings"] = settings

    return merged, changed


def _ensure_filament_swap_advanced_config():
    path = _filament_swap_advanced_config_path()
    defaults = _default_filament_swap_commands()
    if path is None:
        return defaults, None, False
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        path.write_text(json.dumps(defaults, indent=2) + "\n", encoding="utf-8")
        try:
            path.chmod(0o600)
        except OSError:
            pass
        return defaults, path, True
    loaded = _load_filament_swap_commands()
    try:
        raw_loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        raw_loaded = None
    _, changed = _merge_filament_swap_advanced_config(raw_loaded)
    if changed:
        try:
            path.write_text(json.dumps(loaded, indent=2) + "\n", encoding="utf-8")
        except OSError as exc:
            log.warning("Could not update filament swap command config defaults: %s", exc)
    return loaded, path, False


def _load_filament_swap_commands():
    path = _filament_swap_advanced_config_path()
    defaults = _default_filament_swap_commands()
    if path is None or not path.exists():
        return defaults
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        log.warning("Could not load filament swap command config; using defaults: %s", exc)
        return defaults
    merged, _ = _merge_filament_swap_advanced_config(loaded)
    return merged


def _filament_swap_advanced_settings():
    settings = _load_filament_swap_commands().get("settings") or {}
    return settings if isinstance(settings, dict) else {}


def _filament_swap_advanced_number(key, default, minimum=None, maximum=None, integer=False):
    raw = _filament_swap_advanced_settings().get(key, default)
    try:
        value = int(float(raw)) if integer else float(raw)
    except (TypeError, ValueError):
        log.warning("Invalid filament swap advanced setting '%s'; using default", key)
        value = default
    if minimum is not None and value < minimum:
        log.warning("Filament swap advanced setting '%s' is below minimum; using default", key)
        value = default
    if maximum is not None and value > maximum:
        log.warning("Filament swap advanced setting '%s' is above maximum; using default", key)
        value = default
    return value


def _filament_swap_command_template(command_name):
    commands = _load_filament_swap_commands().get("commands") or {}
    default_commands = FILAMENT_SWAP_ADVANCED_CONFIG_DEFAULT["commands"]
    return _coerce_filament_swap_command(commands.get(command_name, default_commands.get(command_name, "")))


def _format_filament_swap_command(command_name, required=False, **values):
    template = _filament_swap_command_template(command_name)
    if not template.strip():
        if not required:
            return ""
        template = FILAMENT_SWAP_ADVANCED_CONFIG_DEFAULT["commands"].get(command_name, "")
        if not template.strip():
            return ""
    try:
        return template.format(**values)
    except (KeyError, IndexError, ValueError) as exc:
        log.warning("Invalid filament swap command template '%s': %s; using default", command_name, exc)
        default_template = FILAMENT_SWAP_ADVANCED_CONFIG_DEFAULT["commands"].get(command_name, "")
        return default_template.format(**values)


def _open_file_with_default_app(path):
    path = Path(path)
    if os.name == "nt" and hasattr(os, "startfile"):
        os.startfile(str(path))  # type: ignore[attr-defined]
        return True
    opener = shutil.which("xdg-open") or shutil.which("open")
    if not opener:
        return False
    subprocess.Popen([opener, str(path)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return True


def _build_filament_move_gcode(delta_mm, feedrate_mm_min=FILAMENT_SERVICE_FEEDRATE_MM_MIN):
    extrusion = _format_extrusion_mm(delta_mm)
    return "\n".join([
        "M83",
        f"G1 E{extrusion} F{int(feedrate_mm_min)}",
        "M400",
        "M82",
    ])


def _build_filament_swap_z_lift_gcode(
    z_lift_mm=FILAMENT_SERVICE_SWAP_Z_LIFT_MM,
    z_feedrate_mm_min=FILAMENT_SERVICE_SWAP_Z_FEEDRATE_MM_MIN,
):
    return _format_filament_swap_command(
        "z_lift",
        z_lift_mm=_format_extrusion_mm(z_lift_mm),
        z_feedrate=int(z_feedrate_mm_min),
    )


def _serialize_filament_swap_state(state):
    if not state:
        return {"pending": False, "swap": None}
    home_pause_until = state.get("home_pause_until")
    home_pause_remaining_s = None
    if home_pause_until:
        try:
            home_pause_remaining_s = max(0, round(float(home_pause_until) - time.time(), 1))
        except (TypeError, ValueError):
            home_pause_until = None
    return {
        "pending": True,
        "swap": {
            "token": state["token"],
            "created_at": state["created_at"],
            "printer_index": _service_printer_index(state.get("printer_index")),
            "mode": state.get("mode", "legacy"),
            "phase": state.get("phase", "await_manual_swap"),
            "message": state.get("message"),
            "error": state.get("error"),
            "unload_profile_id": state["unload_profile_id"],
            "unload_profile_name": state["unload_profile_name"],
            "load_profile_id": state["load_profile_id"],
            "load_profile_name": state["load_profile_name"],
            "unload_temp_c": state["unload_temp_c"],
            "load_temp_c": state["load_temp_c"],
            "prime_length_mm": state.get("prime_length_mm"),
            "unload_length_mm": state["unload_length_mm"],
            "load_length_mm": state["load_length_mm"],
            "z_lift_mm": state.get("z_lift_mm"),
            "park_x_mm": state.get("park_x_mm"),
            "park_y_mm": state.get("park_y_mm"),
            "home_pause_s": state.get("home_pause_s"),
            "home_pause_started_at": state.get("home_pause_started_at"),
            "home_pause_until": home_pause_until,
            "home_pause_remaining_s": home_pause_remaining_s,
            "manual_swap_preheat_temp_c": state.get("manual_swap_preheat_temp_c"),
        },
    }


def _filament_swap_states_locked():
    states = app.filament_swap_state
    if states is None:
        app.filament_swap_state = {}
        return app.filament_swap_state

    if isinstance(states, dict) and "token" in states:
        printer_index = _service_printer_index(states.get("printer_index"))
        states["printer_index"] = printer_index
        app.filament_swap_state = {printer_index: states}
        return app.filament_swap_state

    if not isinstance(states, dict):
        app.filament_swap_state = {}
        return app.filament_swap_state

    normalized = {}
    changed = False
    for raw_printer_index, state in list(states.items()):
        if not isinstance(state, dict):
            changed = True
            continue
        printer_index = _service_printer_index(raw_printer_index)
        state["printer_index"] = printer_index
        normalized[printer_index] = state
        changed = changed or printer_index != raw_printer_index

    if changed:
        app.filament_swap_state = normalized
        return app.filament_swap_state
    return states


def _filament_swap_state_by_token_locked(states, token, printer_index=None):
    if token is None:
        return None, None

    if printer_index is not None:
        resolved_index = _service_printer_index(printer_index)
        state = states.get(resolved_index)
        if state is not None and state.get("token") == token:
            return resolved_index, state
        return None, None

    for resolved_index, state in states.items():
        if state is not None and state.get("token") == token:
            return resolved_index, state
    return None, None


def _filament_swap_state_get(token=None, printer_index=None):
    with app.filament_swap_lock:
        states = _filament_swap_states_locked()
        if token is not None:
            _, state = _filament_swap_state_by_token_locked(states, token, printer_index=printer_index)
            return dict(state) if state is not None else None

        state = states.get(_service_printer_index(printer_index))
        if state is None:
            return None
        return dict(state)


def _filament_swap_state_set_if_absent(state):
    with app.filament_swap_lock:
        states = _filament_swap_states_locked()
        state = dict(state)
        printer_index = _service_printer_index(state.get("printer_index"))
        if states.get(printer_index) is not None:
            return None
        thread = app.filament_swap_threads.get(printer_index)
        if thread is not None and thread.is_alive():
            return None
        state["printer_index"] = printer_index
        states[printer_index] = state
        return dict(state)


def _filament_swap_state_update(token, printer_index=None, **updates):
    with app.filament_swap_lock:
        states = _filament_swap_states_locked()
        _, state = _filament_swap_state_by_token_locked(states, token, printer_index=printer_index)
        if state is None:
            return None
        if updates.get("phase") != "homing":
            updates.setdefault("home_pause_started_at", None)
            updates.setdefault("home_pause_until", None)
        state.update(updates)
        return dict(state)


def _filament_swap_state_clear(token=None, printer_index=None):
    with app.filament_swap_lock:
        states = _filament_swap_states_locked()
        if token is not None:
            resolved_index, state = _filament_swap_state_by_token_locked(
                states,
                token,
                printer_index=printer_index,
            )
        else:
            resolved_index = _service_printer_index(printer_index)
            state = states.get(resolved_index)
        if state is None:
            return None
        states.pop(resolved_index, None)
        return dict(state)


def _filament_swap_claim_stage(token, printer_index=None, **updates):
    """Atomically move a swap out of a waiting phase into a running one.

    Returns the updated state, or None when the swap is gone, a stage is
    already running, or a previous worker thread is still alive. Doing the
    check and the update under one lock keeps two concurrent confirms from
    both starting a load worker.
    """
    with app.filament_swap_lock:
        states = _filament_swap_states_locked()
        resolved_index, state = _filament_swap_state_by_token_locked(
            states,
            token,
            printer_index=printer_index,
        )
        if state is None or state.get("phase") in _FILAMENT_SWAP_RUNNING_PHASES:
            return None
        thread = app.filament_swap_threads.get(resolved_index)
        if thread is not None and thread.is_alive():
            return None
        if updates.get("phase") != "homing":
            updates.setdefault("home_pause_started_at", None)
            updates.setdefault("home_pause_until", None)
        state.update(updates)
        return dict(state)


def _filament_swap_cooldown(printer_index):
    """Best-effort nozzle heater off; used on every non-success worker exit."""
    try:
        with borrow_mqtt(printer_index) as mqtt:
            if mqtt:
                mqtt.send_gcode(_format_filament_swap_command("cooldown_nozzle", required=True))
    except Exception as exc:
        log.warning("Filament swap: could not send nozzle cooldown: %s", exc)


def _filament_swap_start_background(target, token, printer_index):
    thread = threading.Thread(target=target, args=(token,), daemon=True)
    # Register before start so a cancel or a new start never misses a live worker.
    with app.filament_swap_lock:
        app.filament_swap_threads[_service_printer_index(printer_index)] = thread
    thread.start()
    return thread


def _send_filament_service_gcode(gcode, printer_index=None):
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            raise ConnectionError("MQTT service unavailable")
        if mqtt.is_printing:
            raise RuntimeError("Filament service commands are blocked while a print is active")
        mqtt.send_gcode(gcode)


def _assert_filament_service_ready(mqtt):
    if not mqtt:
        raise ConnectionError("MQTT service unavailable")
    if mqtt.is_printing:
        raise RuntimeError("Filament service commands are blocked while a print is active")


class _FilamentSwapCancelled(Exception):
    pass


def _wait_for_filament_swap_delay(delay_s, should_continue=None):
    deadline = time.monotonic() + max(0.0, float(delay_s or 0.0))
    while time.monotonic() < deadline:
        if should_continue is not None and not should_continue():
            raise _FilamentSwapCancelled()
        time.sleep(min(0.25, max(0.0, deadline - time.monotonic())))


def _wait_for_filament_swap_home(should_continue=None, pause_s=None):
    delay_s = FILAMENT_SERVICE_SWAP_HOME_SETTLE_S if pause_s is None else pause_s
    _wait_for_filament_swap_delay(delay_s, should_continue=should_continue)


def _filament_swap_motion_wait_s(length_mm, feedrate_mm_min):
    try:
        length = abs(float(length_mm))
        feedrate = max(1.0, float(feedrate_mm_min))
    except (TypeError, ValueError):
        return FILAMENT_SERVICE_SWAP_MOTION_SETTLE_S
    return max(0.5, (length / feedrate * 60.0) + FILAMENT_SERVICE_SWAP_MOTION_SETTLE_S)


def _wait_for_filament_swap_motion(length_mm, feedrate_mm_min, should_continue=None):
    _wait_for_filament_swap_delay(
        _filament_swap_motion_wait_s(length_mm, feedrate_mm_min),
        should_continue=should_continue,
    )


def _wait_for_filament_swap_z_lift(
    z_lift_mm,
    z_feedrate_mm_min=FILAMENT_SERVICE_SWAP_Z_FEEDRATE_MM_MIN,
    should_continue=None,
):
    try:
        z_seconds = abs(float(z_lift_mm)) / max(1.0, float(z_feedrate_mm_min)) * 60.0
    except (TypeError, ValueError):
        z_seconds = 0.0
    _wait_for_filament_swap_delay(
        z_seconds + FILAMENT_SERVICE_SWAP_MOTION_SETTLE_S,
        should_continue=should_continue,
    )


def _send_filament_swap_z_lift(
    mqtt,
    z_lift_mm,
    z_feedrate_mm_min=FILAMENT_SERVICE_SWAP_Z_FEEDRATE_MM_MIN,
    should_continue=None,
):
    for command_name in ("relative_mode", "z_lift", "wait_for_moves", "absolute_mode"):
        if command_name == "z_lift":
            gcode = _build_filament_swap_z_lift_gcode(z_lift_mm, z_feedrate_mm_min)
        else:
            gcode = _format_filament_swap_command(command_name)
        if gcode.strip():
            mqtt.send_gcode(gcode)
    _wait_for_filament_swap_z_lift(
        z_lift_mm,
        z_feedrate_mm_min=z_feedrate_mm_min,
        should_continue=should_continue,
    )


def _send_filament_swap_home_all(mqtt, should_continue=None, pause_s=None):
    home_command = _format_filament_swap_command("home_all").strip()
    native_prefix = "native:"
    if home_command.lower().startswith(native_prefix):
        axis = home_command[len(native_prefix):].strip().lower()
        axis = axis.removeprefix("home_") or "all"
        send_home = getattr(mqtt, "send_home", None)
        if callable(send_home):
            send_home(axis)
        else:
            mqtt.send_gcode("G28")
    elif home_command:
        mqtt.send_gcode(home_command)
    else:
        mqtt.send_gcode("G28")
    _wait_for_filament_swap_home(should_continue=should_continue, pause_s=pause_s)


def _wait_for_filament_service_nozzle(mqtt, target_temp_c, should_continue=None, tolerance_c=FILAMENT_SERVICE_HEAT_TOLERANCE_C):
    deadline = time.monotonic() + FILAMENT_SERVICE_HEAT_TIMEOUT_S
    next_query = 0.0
    last_temp = mqtt.nozzle_temp
    target_ready = int(target_temp_c) - max(0, int(tolerance_c))
    require_fresh_temp = hasattr(mqtt, "nozzle_temp_updated_at")

    while time.monotonic() < deadline:
        if should_continue is not None and not should_continue():
            raise _FilamentSwapCancelled()
        now = time.monotonic()
        if now >= next_query:
            request_status = getattr(mqtt, "request_status", None)
            if callable(request_status):
                request_status()
            next_query = now + 2.0

        current_temp = mqtt.nozzle_temp
        if current_temp is not None:
            last_temp = current_temp
            temp_updated_at = getattr(mqtt, "nozzle_temp_updated_at", 0.0)
            fresh_enough = (
                not require_fresh_temp
                or not temp_updated_at
                or time.time() - temp_updated_at <= FILAMENT_SERVICE_TEMP_MAX_AGE_S
            )
            if current_temp >= target_ready and fresh_enough:
                return current_temp

        time.sleep(FILAMENT_SERVICE_HEAT_POLL_S)

    raise TimeoutError(
        f"Nozzle did not reach {int(target_temp_c)}°C within {int(FILAMENT_SERVICE_HEAT_TIMEOUT_S)}s "
        f"(last seen: {last_temp if last_temp is not None else 'unknown'}°C)"
    )


def _wait_for_filament_service_nozzle_target(mqtt, target_temp_c, should_continue=None):
    if not hasattr(mqtt, "nozzle_temp_target"):
        _wait_for_filament_swap_delay(0.25, should_continue=should_continue)
        return None

    target_temp_c = int(target_temp_c)
    deadline = time.monotonic() + FILAMENT_SERVICE_TARGET_ACK_TIMEOUT_S
    next_query = 0.0
    last_target = getattr(mqtt, "nozzle_temp_target", None)

    while time.monotonic() < deadline:
        if should_continue is not None and not should_continue():
            raise _FilamentSwapCancelled()

        now = time.monotonic()
        if now >= next_query:
            request_status = getattr(mqtt, "request_status", None)
            if callable(request_status):
                request_status()
            next_query = now + 0.5

        current_target = getattr(mqtt, "nozzle_temp_target", None)
        if current_target is not None:
            last_target = current_target
            try:
                if int(round(float(current_target))) == target_temp_c:
                    return current_target
            except (TypeError, ValueError):
                pass

        time.sleep(0.25)

    log.warning(
        "Filament swap: nozzle target %sC was not observed during swap (last target: %s); continuing",
        target_temp_c,
        last_target if last_target is not None else "unknown",
    )
    return last_target


def _filament_service_nozzle_target_matches(observed_target, target_temp_c):
    if observed_target is None:
        return False
    try:
        return int(round(float(observed_target))) == int(target_temp_c)
    except (TypeError, ValueError):
        return False


def _send_filament_service_nozzle_target(mqtt, target_temp_c, should_continue=None, attempts=3):
    target_temp_c = int(target_temp_c)
    last_target = None
    can_observe_target = hasattr(mqtt, "nozzle_temp_target")
    for _ in range(max(1, int(attempts))):
        if should_continue is not None and not should_continue():
            raise _FilamentSwapCancelled()
        mqtt.send_gcode(_format_filament_swap_command("set_nozzle_temp", required=True, temp_c=target_temp_c))
        last_target = _wait_for_filament_service_nozzle_target(
            mqtt,
            target_temp_c,
            should_continue=should_continue,
        )
        if (
            not can_observe_target
            or _filament_service_nozzle_target_matches(last_target, target_temp_c)
        ):
            return last_target
        _wait_for_filament_swap_delay(0.75, should_continue=should_continue)
    return last_target


def _filament_service_manual_swap_temp(settings, printer_index=None, cfg=None):
    raw_temp = settings.get("manual_swap_preheat_temp_c", FILAMENT_SERVICE_MANUAL_SWAP_DEFAULT_TEMP_C)
    try:
        temp_c = int(raw_temp)
    except (TypeError, ValueError):
        temp_c = FILAMENT_SERVICE_MANUAL_SWAP_DEFAULT_TEMP_C
    return max(FILAMENT_SERVICE_MANUAL_SWAP_MIN_TEMP_C, min(_hotend_nozzle_max_c(cfg, printer_index=printer_index), temp_c))


def _run_legacy_swap_unload(token):
    state = _filament_swap_state_get(token)
    if not state:
        return

    printer_index = _service_printer_index(state.get("printer_index"))

    def should_continue():
        return _filament_swap_state_get(token, printer_index=printer_index) is not None

    def ensure_continue():
        if not should_continue():
            raise _FilamentSwapCancelled()

    try:
        prime_length_mm = state.get("prime_length_mm", FILAMENT_SERVICE_SWAP_PRIME_DEFAULT_LENGTH_MM)
        unload_length_mm = state["unload_length_mm"]
        prime_feedrate_mm_min = state.get(
            "prime_feedrate_mm_min",
            FILAMENT_SERVICE_SWAP_PRIME_FEEDRATE_MM_MIN,
        )
        unload_feedrate_mm_min = state.get(
            "unload_feedrate_mm_min",
            FILAMENT_SERVICE_SWAP_UNLOAD_FEEDRATE_MM_MIN,
        )
        home_pause_s = state.get("home_pause_s", FILAMENT_SERVICE_SWAP_HOME_SETTLE_S)
        prime_gcode = _format_filament_swap_command(
            "prime",
            prime_length_mm=_format_extrusion_mm(prime_length_mm),
            prime_feedrate=int(prime_feedrate_mm_min),
        )
        unload_gcode = _format_filament_swap_command(
            "unload",
            unload_length_mm=_format_extrusion_mm(unload_length_mm),
            unload_feedrate=int(unload_feedrate_mm_min),
        )
        home_preheat_temp_c = min(
            int(state["unload_temp_c"]),
            int(state.get("manual_swap_preheat_temp_c") or FILAMENT_SERVICE_SWAP_HOME_READY_TEMP_C),
        )
        home_ready_temp_c = home_preheat_temp_c
        with borrow_mqtt(printer_index) as mqtt:
            _assert_filament_service_ready(mqtt)

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="heating_unload",
                message=f"Heating nozzle to {home_preheat_temp_c}°C before homing...",
                error=None,
            )
            mqtt.send_gcode(_format_filament_swap_command("set_nozzle_temp", required=True, temp_c=home_preheat_temp_c))
            _wait_for_filament_service_nozzle(
                mqtt,
                home_ready_temp_c,
                should_continue=should_continue,
                tolerance_c=0,
            )
            ensure_continue()

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="heating_unload",
                message=f"Setting nozzle target to {state['unload_temp_c']}C for unload...",
                error=None,
            )
            _send_filament_service_nozzle_target(
                mqtt,
                state["unload_temp_c"],
                should_continue=should_continue,
            )
            ensure_continue()

            home_pause_started_at = time.time()
            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="homing",
                message=(
                    f"Homing all axes before filament swap. Waiting {home_pause_s:g}s before raising Z."
                ),
                home_pause_started_at=home_pause_started_at,
                home_pause_until=home_pause_started_at + max(0.0, float(home_pause_s or 0.0)),
                error=None,
            )
            _send_filament_swap_home_all(mqtt, should_continue=should_continue, pause_s=home_pause_s)
            ensure_continue()

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="heating_unload",
                message=f"Reapplying nozzle target {state['unload_temp_c']}C after homing...",
                error=None,
            )
            _send_filament_service_nozzle_target(
                mqtt,
                state["unload_temp_c"],
                should_continue=should_continue,
            )
            ensure_continue()

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="homing",
                message=(
                    f"Raising Z {state.get('z_lift_mm', FILAMENT_SERVICE_SWAP_Z_LIFT_MM)} mm..."
                ),
                home_pause_started_at=None,
                home_pause_until=None,
                error=None,
            )
            _send_filament_swap_z_lift(
                mqtt,
                state.get("z_lift_mm", FILAMENT_SERVICE_SWAP_Z_LIFT_MM),
                z_feedrate_mm_min=state.get("z_feedrate_mm_min", FILAMENT_SERVICE_SWAP_Z_FEEDRATE_MM_MIN),
                should_continue=should_continue,
            )
            ensure_continue()

            _send_filament_service_nozzle_target(
                mqtt,
                state["unload_temp_c"],
                should_continue=should_continue,
            )
            ensure_continue()

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="heating_unload",
                message=f"Waiting for nozzle to reach {state['unload_temp_c']}°C for unload...",
                error=None,
            )
            _wait_for_filament_service_nozzle(
                mqtt,
                state["unload_temp_c"],
                should_continue=should_continue,
            )
            ensure_continue()

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="priming_unload",
                message=(
                    f"Extruding {prime_length_mm} mm before unloading "
                    f"{state['unload_profile_name']}..."
                ),
                error=None,
            )
            mqtt.send_gcode(prime_gcode)
            _wait_for_filament_swap_motion(
                prime_length_mm,
                prime_feedrate_mm_min,
                should_continue=should_continue,
            )
            ensure_continue()

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="unloading",
                message=f"Retracting {unload_length_mm} mm for {state['unload_profile_name']}...",
                error=None,
            )
            mqtt.send_gcode(unload_gcode)
            _wait_for_filament_swap_motion(
                unload_length_mm,
                unload_feedrate_mm_min,
                should_continue=should_continue,
            )
            ensure_continue()

        _filament_swap_state_update(
            token,
            printer_index=printer_index,
            phase="await_manual_swap",
            message=(
                "Unload finished. Replace the filament, feed the new filament into the extruder, "
                "then click Continue to load and purge."
            ),
            error=None,
        )
    except _FilamentSwapCancelled:
        _filament_swap_state_clear(token, printer_index=printer_index)
        # The cancel route also cools down, but only after a bounded join; the
        # worker's own last command must never leave the heater on.
        _filament_swap_cooldown(printer_index)
    except (RuntimeError, TimeoutError, ConnectionError) as exc:
        _filament_swap_state_update(
            token,
            printer_index=printer_index,
            phase="error",
            message=f"Automatic unload failed: {exc}",
            error=str(exc),
        )
        _filament_swap_cooldown(printer_index)
    except Exception as exc:
        log.exception("Filament swap unload worker crashed unexpectedly")
        _filament_swap_state_update(
            token,
            printer_index=printer_index,
            phase="error",
            message=f"Automatic unload failed: {exc}",
            error=str(exc),
        )
        _filament_swap_cooldown(printer_index)


def _run_legacy_swap_load(token):
    state = _filament_swap_state_get(token)
    if not state:
        return

    printer_index = _service_printer_index(state.get("printer_index"))

    def should_continue():
        return _filament_swap_state_get(token, printer_index=printer_index) is not None

    def ensure_continue():
        if not should_continue():
            raise _FilamentSwapCancelled()

    try:
        load_length_mm = state["load_length_mm"]
        load_feedrate_mm_min = state.get("load_feedrate_mm_min", FILAMENT_SERVICE_FEEDRATE_MM_MIN)
        load_gcode = _format_filament_swap_command(
            "load",
            load_length_mm=_format_extrusion_mm(load_length_mm),
            load_feedrate=int(load_feedrate_mm_min),
        )
        purge_started = False
        with borrow_mqtt(printer_index) as mqtt:
            _assert_filament_service_ready(mqtt)
            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="heating_load",
                message=f"Heating nozzle to {state['load_temp_c']}°C for load / purge...",
                error=None,
            )
            _send_filament_service_nozzle_target(
                mqtt,
                state["load_temp_c"],
                should_continue=should_continue,
            )
            _wait_for_filament_service_nozzle(
                mqtt,
                state["load_temp_c"],
                should_continue=should_continue,
            )
            ensure_continue()

            _filament_swap_state_update(
                token,
                printer_index=printer_index,
                phase="loading",
                message=(
                    f"Loading / purging {state['load_profile_name']} "
                    f"({load_length_mm} mm)..."
                ),
                error=None,
            )
            try:
                mqtt.send_gcode(load_gcode)
                purge_started = True
                _wait_for_filament_swap_motion(
                    load_length_mm,
                    load_feedrate_mm_min,
                    should_continue=should_continue,
                )
                ensure_continue()
            finally:
                if purge_started:
                    _filament_swap_state_update(
                        token,
                        printer_index=printer_index,
                        phase="cooling_down",
                        message="Load / purge finished. Sending nozzle cooldown...",
                        error=None,
                    )
                    _wait_for_filament_swap_delay(
                        state.get("cooldown_delay_s", FILAMENT_SERVICE_SWAP_COOLDOWN_DELAY_S),
                        should_continue=None,
                    )
                    mqtt.send_gcode(_format_filament_swap_command("cooldown_nozzle", required=True))

        _filament_swap_state_clear(token, printer_index=printer_index)
    except _FilamentSwapCancelled:
        _filament_swap_state_clear(token, printer_index=printer_index)
        # The cancel route also cools down, but only after a bounded join; the
        # worker's own last command must never leave the heater on.
        _filament_swap_cooldown(printer_index)
    except (RuntimeError, TimeoutError, ConnectionError) as exc:
        _filament_swap_state_update(
            token,
            printer_index=printer_index,
            phase="error",
            message=f"Automatic load / purge failed: {exc}",
            error=str(exc),
        )
        _filament_swap_cooldown(printer_index)
    except Exception as exc:
        log.exception("Filament swap load worker crashed unexpectedly")
        _filament_swap_state_update(
            token,
            printer_index=printer_index,
            phase="error",
            message=f"Automatic load / purge failed: {exc}",
            error=str(exc),
        )
        _filament_swap_cooldown(printer_index)


def _z_offset_steps_to_mm(steps):
    if steps is None:
        return None
    return round(int(steps) * Z_OFFSET_STEP_MM, 2)


def _z_offset_mm_to_steps(mm_value):
    return int(round(mm_value / Z_OFFSET_STEP_MM))


def _format_signed_mm(mm_value):
    return f"{mm_value:+.2f}"


def _serialize_z_offset_state(state):
    state = dict(state or {})
    mm_value = state.get("mm")
    if mm_value is None:
        steps = state.get("steps")
        mm_value = _z_offset_steps_to_mm(steps)
        state["mm"] = mm_value
    state["display"] = f"{mm_value:.2f} mm" if mm_value is not None else "unknown"
    state.pop("seq", None)
    return state


def _parse_z_offset_mm(payload, key):
    if not isinstance(payload, dict) or key not in payload:
        raise ValueError(f"Missing {key}")
    try:
        value = float(payload[key])
    except (TypeError, ValueError):
        raise ValueError(f"{key} must be a number")
    if not math.isfinite(value):
        raise ValueError(f"{key} must be finite")
    return round(value, 2)


def _set_printer_z_offset(mqtt, target_mm, current=None):
    if not (Z_OFFSET_MIN_MM <= target_mm <= Z_OFFSET_MAX_MM):
        raise ValueError(f"target_mm must be between {Z_OFFSET_MIN_MM} and {Z_OFFSET_MAX_MM} mm")
    target_steps = _z_offset_mm_to_steps(target_mm)
    if current is None:
        current = mqtt.refresh_z_offset(timeout=Z_OFFSET_REFRESH_TIMEOUT_S)
    current_steps = current["steps"]
    current_mm = current["mm"]
    delta_steps = target_steps - current_steps
    delta_mm = _z_offset_steps_to_mm(delta_steps)

    if delta_steps == 0:
        return {
            "status": "ok",
            "message": f"Z-offset already at {target_mm:.2f} mm.",
            "changed": False,
            "current": _serialize_z_offset_state(current),
            "target": {
                "steps": target_steps,
                "mm": _z_offset_steps_to_mm(target_steps),
                "display": f"{target_mm:.2f} mm",
            },
            "delta": {
                "steps": 0,
                "mm": 0.0,
                "display": "+0.00 mm",
            },
        }

    mqtt.send_gcode(f"M290 Z{_format_signed_mm(delta_mm)}")
    confirmed = mqtt.wait_for_z_offset_target(
        target_steps,
        after_seq=current["seq"],
        timeout=Z_OFFSET_CONFIRM_TIMEOUT_S,
    )
    mqtt.send_gcode("M500")

    return {
        "status": "ok",
        "message": (
            f"Z-offset moved from {current_mm:.2f} mm to {confirmed['mm']:.2f} mm "
            f"via M290 Z{_format_signed_mm(delta_mm)} and saved with M500."
        ),
        "changed": True,
        "current": _serialize_z_offset_state(current),
        "target": {
            "steps": target_steps,
            "mm": _z_offset_steps_to_mm(target_steps),
            "display": f"{target_mm:.2f} mm",
        },
        "delta": {
            "steps": delta_steps,
            "mm": delta_mm,
            "display": f"{delta_mm:+.2f} mm",
        },
        "confirmed": _serialize_z_offset_state(confirmed),
    }


# autopep8: off
import web.service.pppp
import web.service.video
import web.service.mqtt
import web.service.filetransfer
from web.service.filament import FilamentStore
# autopep8: on


def _ws_request_authorized():
    """True if this WebSocket handshake carries valid auth (or no API key is configured)."""
    api_key = app.config.get("api_key")
    if not api_key:
        return True
    if _session_is_authenticated():
        return True
    header_key = request.headers.get("X-Api-Key")
    if header_key and secrets.compare_digest(header_key, api_key):
        return True
    query_key = request.args.get("apikey")
    return bool(query_key and secrets.compare_digest(query_key, api_key))


def _validate_ws_auth(sock):
    """Check API key auth for WebSocket routes.

    Flask's before_request runs for WebSocket routes too, but doesn't block
    unauthenticated GETs (WS paths aren't in _PROTECTED_GET_PATHS) — so each
    handler must call this explicitly to enforce auth when a key is
    configured.  Auth succeeds if ANY of:
      - No API key is configured (backwards compatible)
      - Session cookie has authenticated=True
      - X-Api-Key header matches the configured key
      - ?apikey= query parameter matches the configured key

    Returns True if authorized, False otherwise.  On failure, sends an
    error JSON message and the caller should return to close the socket.
    """
    api_key = app.config.get("api_key")
    if not api_key:
        return True
    if _session_is_authenticated():
        return True
    header_key = request.headers.get("X-Api-Key")
    if header_key and secrets.compare_digest(header_key, api_key):
        return True
    query_key = request.args.get("apikey")
    if query_key and secrets.compare_digest(query_key, api_key):
        return True
    try:
        sock.send(json.dumps({"error": "unauthorized"}))
    except Exception as exc:
        log.debug(f"WS auth rejection send failed (client may have disconnected): {exc}")
    return False


@sock.route("/ws/mqtt")
def mqtt(sock):
    """
    Handles receiving and sending messages on the 'mqttqueue' stream service through websocket
    """
    if not app.config["login"]:
        return
    printer_index = _requested_printer_index()
    if _printer_is_unsupported(printer_index=printer_index):
        return
    if not _validate_ws_auth(sock):
        return

    # Cancel any reconnect back-off — the user just opened a browser tab,
    # which means they expect the connection to be live.
    _mqtt_svc_ref = get_mqtt_service(printer_index)
    if _mqtt_svc_ref is not None and getattr(_mqtt_svc_ref, "_silent_reconnect_count", 0) >= 3:
        if hasattr(_mqtt_svc_ref, "reset_reconnect_backoff"):
            log.info("/ws/mqtt: new client connected, cancelling MQTT reconnect back-off")
            _mqtt_svc_ref.reset_reconnect_backoff()
    try:
        for data in stream_mqtt(
            printer_index, maxsize=MQTT_STREAM_QUEUE_MAX, keep_streaming=_ws_connected(sock)
        ):
            log.debug(f"MQTT message: {data}")
            sock.send(json.dumps(data))
    except ConnectionClosed:
        log.debug("/ws/mqtt closed by client")
    except OSError as exc:
        log.debug(f"/ws/mqtt closed during send: {exc}")
    except Exception as exc:
        log.warning(f"/ws/mqtt error: {exc}")
        log.info("Stack trace:", exc_info=True)


@sock.route("/ws/video")
def video(sock):
    """
    Handles receiving and sending messages on the 'videoqueue' stream service through websocket.

    Each connected client expresses intent to receive video by connecting here.
    video_enabled is set True on connect and cleared when the last client disconnects,
    so multiple tabs can independently enable/disable without interfering.
    """
    if not app.config["login"]:
        return
    printer_index = _requested_printer_index()
    if not _printer_video_supported(printer_index=printer_index) or _printer_is_unsupported(printer_index=printer_index):
        return
    if not _validate_ws_auth(sock):
        return

    vq = get_video_service(printer_index)
    if not vq:
        return

    vq.viewer_connected()
    try:
        for msg in stream_videoqueue(
            printer_index, maxsize=VIDEO_STREAM_QUEUE_MAX, keep_streaming=_ws_connected(sock)
        ):
            payload = getattr(msg, "data", None)
            if not payload:
                continue
            sock.send(payload)
    except ConnectionClosed:
        log.debug("/ws/video closed by client")
    except OSError as exc:
        log.debug(f"/ws/video closed during send: {exc}")
    except Exception as exc:
        log.warning(f"/ws/video error: {exc}")
        log.info("Stack trace:", exc_info=True)
    finally:
        # /ws/video is only a consumer of the shared video service.
        # The explicit owner of video enable/disable is /ws/ctrl via
        # {"video_enabled": true/false}.  Do not tear the service down here,
        # because transient websocket disconnects or reconnects would otherwise
        # stop live video for the whole app.
        try:
            vq.viewer_disconnected()
        except Exception as exc:
            log.debug(f"/ws/video cleanup failed: {exc}")


def _maybe_start_pppp_probe(reason="scheduled", printer_index=None):
    """Spawn a shared probe thread if one isn't already running and clients are watching."""
    import web.service.pppp as pppp_svc

    printer_index = _requested_printer_index() if printer_index is None else int(printer_index)
    probe = _get_pppp_probe_state(printer_index)

    pppp_service = get_pppp_service(printer_index)
    if pppp_service is not None and getattr(pppp_service, "wanted", False):
        log.debug(
            "Skipping PPPP probe for printer_index=%s because PPPP service is already reconnecting "
            "(state=%s, connected=%s)",
            printer_index,
            getattr(pppp_service, "state", None),
            getattr(pppp_service, "connected", False),
        )
        return

    video_service = get_video_service(printer_index)
    if video_service is not None and getattr(video_service, "_awaiting_pppp_recycle", False):
        log.debug(
            "Skipping PPPP probe for printer_index=%s because VideoQueue is recycling PPPP in place "
            "(wanted=%s, video_enabled=%s, timelapse_enabled=%s)",
            printer_index,
            getattr(video_service, "wanted", False),
            getattr(video_service, "video_enabled", False),
            getattr(video_service, "timelapse_enabled", False),
        )
        return

    with app.pppp_probe_lock:
        thread = probe["thread"]
        if thread is not None and thread.is_alive():
            return  # already running
        if probe["client_count"] <= 0:
            return  # no clients watching, don't probe

        config = app.config["config"]
        idx = printer_index

        def _run():
            result = pppp_svc.probe_pppp(config, idx)
            with app.pppp_probe_lock:
                probe["result"] = result
                probe["last_time"] = time.monotonic()
                if result:
                    probe["fail_count"] = 0
                else:
                    probe["fail_count"] += 1
                fail_count = probe["fail_count"]
            log.info(
                "PPPP probe result for printer_index=%s: %s (fail_count=%s)",
                idx,
                "ok" if result else "fail",
                fail_count,
            )

        t = threading.Thread(target=_run, daemon=True)
        probe["thread"] = t
        t.start()
        log.info(
            "Starting PPPP probe for printer_index=%s (%s, fail_count=%s)",
            printer_index,
            reason,
            probe["fail_count"],
        )


def _pppp_probe_interval(fail_count: int) -> float:
    """Return seconds to wait before the next PPPP probe.

    fail_count 0-2  → 15 s (fast retry)
    fail_count 3-10 → 60 s (steady state)
    fail_count 11+  → doubles every 10 failures, capped at 300 s
    """
    if fail_count <= 2:
        return 15.0
    extra_doublings = max(0, (fail_count - 3) // 10)
    return min(60.0 * (2 ** extra_doublings), 300.0)


@sock.route("/ws/pppp-state")
def pppp_state(sock):
    """
    Provides the status of the 'pppp' stream service through websocket.

    Uses a passive read of the service registry so this handler never holds
    a PPPP ref and never starts the service on its own.  That way the phone
    app can open its own PPPP session even while the web UI is open.

    When MQTT has been silent for >30 seconds and PPPP is not actively
    connected, a background probe is triggered (at most once per 60s) to
    check if the printer is reachable on the LAN.

    States emitted:
      "dormant"      — service not running (video/timelapse not active)
      "connected"    — service running and PPPP handshake complete, or probe succeeded
      "connecting"   — service wanted and attempting its first handshake
      "disconnected" — service was connected but the connection was lost, or probe failed
    """
    if not app.config["login"]:
        log.info("Websocket connection rejected: no printer configured (use 'config import' or 'config login')")
        return
    printer_index = _requested_printer_index()
    if _printer_is_unsupported(printer_index=printer_index):
        log.info("Websocket connection rejected: printer_index=%s is an unsupported device", printer_index)
        return
    if not _validate_ws_auth(sock):
        return

    log.info("Starting PPPP state websocket handler for printer_index=%s", printer_index)

    last_status = None
    last_source = None
    last_keepalive = 0.0
    pppp_was_connected = False  # True once we see "connected"; resets on dormant
    mqtt_was_stale = False      # tracks previous stale state to detect recovery

    # Scheduling constants
    PROBE_SUCCESS_FRESH_SEC = 5.0  # only trust cached probe success briefly
    MQTT_STALE_AFTER = 30.0  # MQTT considered stale after 30s silence

    # Register this client and kick off an immediate probe if we're the first.
    probe = _get_pppp_probe_state(printer_index)
    with app.pppp_probe_lock:
        probe["client_count"] += 1
        is_first = probe["client_count"] == 1

    if is_first:
        _maybe_start_pppp_probe("first client", printer_index=printer_index)

    try:
        # State only changes are sent, so a client that left during a steady
        # state would otherwise keep this loop (and its probes) running.
        while getattr(sock, "connected", True):
            now = time.time()
            mono_now = time.monotonic()  # probe intervals survive NTP steps

            # Passive read — no ref-count increment, never starts the service.
            probe = _get_pppp_probe_state(printer_index)
            pppp = get_pppp_service(printer_index)
            current_source = "none"

            if pppp is not None and bool(getattr(pppp, "connected", False)):
                current_status = "connected"
                current_source = "service"
                pppp_was_connected = True
                with app.pppp_probe_lock:
                    probe["result"] = None
                    probe["fail_count"] = 0
            else:
                # Check MQTT staleness and detect recovery transition
                mqtt_svc = get_mqtt_service(printer_index)
                mqtt_last = getattr(mqtt_svc, "last_message_time", 0.0) if mqtt_svc else 0.0
                mqtt_stale = mqtt_last > 0 and (now - mqtt_last) > MQTT_STALE_AFTER

                mqtt_recovered = mqtt_was_stale and not mqtt_stale
                if mqtt_recovered:
                    log.info("MQTT recovered — resetting PPPP probe state")
                    with app.pppp_probe_lock:
                        probe["result"] = None
                        probe["fail_count"] = 0
                mqtt_was_stale = mqtt_stale

                # Snapshot shared probe state under lock
                with app.pppp_probe_lock:
                    probe_result = probe["result"]
                    last_probe_time = probe["last_time"]
                    probe_fail_count = probe["fail_count"]

                # Exponential back-off: fast retries → steady 60 s → doubles every 10 failures, capped at 300 s
                next_interval = _pppp_probe_interval(probe_fail_count)

                # Also probe when PPPP was recently connected but service stopped
                # (e.g. last video client disconnected) so the badge refreshes.
                pppp_went_dormant = pppp_was_connected and probe_result is None
                probe_success_fresh = (
                    probe_result is True
                    and last_probe_time > 0
                    and (mono_now - last_probe_time) <= PROBE_SUCCESS_FRESH_SEC
                )
                stale_probe_success = probe_result is True and not probe_success_fresh

                # A stale successful probe should only stop cached-green badges; it should not
                # cause another passive probe by itself or the UI loops while video is off.
                should_probe = (
                    (
                        mqtt_stale
                        or mqtt_recovered
                        or probe_result is False
                        or pppp_went_dormant
                    )
                    and (mono_now - last_probe_time) > next_interval
                )
                if should_probe:
                    reason = ("PPPP service stopped" if pppp_went_dormant
                              else "MQTT recovered" if mqtt_recovered
                              else "MQTT stale" if mqtt_stale
                              else "retry after fail")
                    _maybe_start_pppp_probe(reason, printer_index=printer_index)

                if probe_success_fresh:
                    current_status = "connected"
                    current_source = "probe"
                elif probe_result is False:
                    current_status = "disconnected"
                    current_source = "probe"
                elif pppp is not None and getattr(pppp, "wanted", False) and pppp_was_connected:
                    # Service is still wanted but lost its PPPP connection.
                    current_status = "disconnected"
                    current_source = "service"
                elif pppp is not None and getattr(pppp, "wanted", False):
                    # Wanted but not connected yet: first handshake in progress.
                    current_status = "connecting"
                    current_source = "service"
                else:
                    # Service not running or connecting for the first time → dormant.
                    current_status = "dormant"
                    if pppp is None or not getattr(pppp, "wanted", False):
                        pppp_was_connected = False

            if (
                current_status != last_status
                or current_source != last_source
                or (current_status == "connected" and now - last_keepalive >= 10.0)
            ):
                sock.send(json.dumps({"status": current_status, "source": current_source}))
                last_status = current_status
                last_source = current_source
                if current_status == "connected":
                    last_keepalive = now

            time.sleep(1.0)
    except ConnectionClosed:
        log.debug("WebSocket connection closed by client")
    except Exception as e:
        log.warning(f"Error in PPPP state websocket handler: {e}")
        log.info("Stack trace:", exc_info=True)
    finally:
        try:
            probe = _get_pppp_probe_state(printer_index)
            with app.pppp_probe_lock:
                probe["client_count"] = max(0, int(probe["client_count"]) - 1)
        except Exception as exc:
            log.debug(f"PPPP state cleanup failed: {exc}")
        log.debug("PPPP state websocket handler ending")


@sock.route("/ws/upload")
def upload(sock):
    """
    Provides upload progress updates through websocket
    """
    if not app.config["login"] or app.config.get("unsupported_device"):
        return
    if not _validate_ws_auth(sock):
        return

    try:
        for data in app.svc.stream("filetransfer", maxsize=UPLOAD_STREAM_QUEUE_MAX):
            sock.send(json.dumps(data))
    except ConnectionClosed:
        log.debug("/ws/upload closed by client")
    except OSError as exc:
        log.debug(f"/ws/upload closed during send: {exc}")
    except Exception as exc:
        log.warning(f"/ws/upload error: {exc}")
        log.info("Stack trace:", exc_info=True)


@sock.route("/ws/ctrl")
def ctrl(sock):
    """
    Handles controlling of light and video quality through websocket
    """
    if not app.config["login"]:
        return
    printer_index = _requested_printer_index()
    if _printer_is_unsupported(printer_index=printer_index):
        return
    if not _validate_ws_auth(sock):
        return

    # send a response on connect, to let the client know the connection is ready
    sock.send(json.dumps({"ankerctl": 1}))
    vq = get_video_service(printer_index)
    if vq:
        profile_id = getattr(vq, "saved_video_profile_id", None)
        if profile_id is None:
            profile_id = web.service.video.VIDEO_PROFILE_DEFAULT_ID
        sock.send(json.dumps({"video_profile": profile_id}))

    while True:
        try:
            data = sock.receive()
            if data is None:
                break
            msg = json.loads(data)
        except ConnectionClosed:
            break
        except (json.JSONDecodeError, TypeError) as exc:
            log.warning(f"/ws/ctrl: malformed message, ignoring: {exc}")
            continue
        except Exception as exc:
            log.warning(f"/ws/ctrl: unexpected error, ignoring: {exc}")
            continue

        if "light" in msg:
            if isinstance(msg["light"], bool):
                set_printer_light_state(msg["light"], printer_index)
            else:
                log.warning(f"Invalid 'light' value (expected bool): {msg['light']!r}")

        if "video_profile" in msg:
            if isinstance(msg["video_profile"], str):
                with borrow_videoqueue(printer_index) as vq:
                    vq.api_video_profile(msg["video_profile"])
            else:
                log.warning(f"Invalid 'video_profile' value (expected str): {msg['video_profile']!r}")
        elif "quality" in msg:
            if isinstance(msg["quality"], int) and not isinstance(msg["quality"], bool):
                with borrow_videoqueue(printer_index) as vq:
                    vq.api_video_mode(msg["quality"])
            else:
                log.warning(f"Invalid 'quality' value (expected int): {msg['quality']!r}")

        if "video_enabled" in msg:
            if not isinstance(msg["video_enabled"], bool):
                log.warning(f"Invalid 'video_enabled' value (expected bool): {msg['video_enabled']!r}")
                continue
            vq = get_video_service(printer_index)
            if vq:
                vq.set_video_enabled(msg["video_enabled"])


@app.get("/video")
def video_download():
    """
    Handles the video streaming/downloading feature in the Flask app
    """
    # Enforce API key auth when configured. There is no localhost/origin trust:
    # every caller (incl. the timelapse client) must present the key via session,
    # X-Api-Key header, or ?apikey= query param.
    api_key = app.config.get("api_key")
    if api_key:
        _hdr = request.headers.get("X-Api-Key", "")
        _qry = request.args.get("apikey", "")
        authed = (
            _session_is_authenticated()
            or _is_internal_video_request()
            or _camera_token_valid(request.args.get("camera_token", ""))
            or (_hdr and secrets.compare_digest(_hdr, api_key))
            or (_qry and secrets.compare_digest(_qry, api_key))
        )
        if not authed:
            log.warning("/video rejected: missing or invalid API key")
            return Response("Unauthorized", 401)

    for_timelapse = request.args.get("for_timelapse") == "1"
    printer_index = request.args.get("printer_index", default=app.config.get("printer_index", 0), type=int)

    def generate():
        if not app.config["login"] or not _printer_video_supported(printer_index=printer_index):
            return
        vq = get_video_service(printer_index)
        if not vq:
            for msg in stream_videoqueue(printer_index, maxsize=VIDEO_STREAM_QUEUE_MAX):
                yield msg.data
            return
        if not for_timelapse and not getattr(vq, "video_enabled", False):
            return
        vq.viewer_connected()
        try:
            if vq.state == RunState.Stopped:
                try:
                    vq.start()
                    vq.await_ready()
                except ServiceStoppedError:
                    return
            for msg in stream_videoqueue(printer_index, maxsize=VIDEO_STREAM_QUEUE_MAX):
                yield msg.data
        finally:
            vq.viewer_disconnected()

    return Response(generate(), mimetype="video/mp4")


@app.get("/")
def app_root():
    """
    Renders the html template for the root route, which is the homepage of the Flask app
    """
    # With an API key configured, an unauthenticated browser gets a locked page: the full
    # template embeds the account email, printer serials, LAN IPs, MACs, P2P identifiers and
    # the install path (SEC-05), and its API calls would be refused anyway.
    api_key = app.config.get("api_key")
    header_key = request.headers.get("X-Api-Key")
    header_ok = bool(api_key and header_key and secrets.compare_digest(header_key, api_key))
    if api_key and not header_ok and not _session_is_authenticated():
        return render_template("locked.html")
    config = app.config["config"]
    with config.open() as cfg:
        printers_list = []
        active_printer_index = _service_printer_index(app.config.get("printer_index", 0))
        if cfg:
            anker_config = str(web.config.config_show(cfg))
            config_existing_email = cfg.account.email if cfg.account else ""
            printers = getattr(cfg, "printers", []) or []
            if printers and not (0 <= active_printer_index < len(printers)):
                active_printer_index = 0
            printer = printers[active_printer_index] if printers else None
            if not printers:
                anker_config = (
                    "No printers are configured for this account. "
                    "Import from eufyMake Studio or log in again from Setup."
                )
            upload_rate_mbps, upload_rate_source = cli.util.resolve_upload_rate_mbps_with_source(cfg)
            upload_rate_config = getattr(cfg, "upload_rate_mbps", None)
            country = cfg.account.country if cfg.account else ""
            for i, p in enumerate(printers):
                printers_list.append({
                    "index": i,
                    "name": p.name,
                    "sn": p.sn,
                    "model": p.model,
                    "supported": p.model not in UNSUPPORTED_PRINTERS,
                })
        else:
            anker_config = "No printers found, please load your login config..."
            config_existing_email = ""
            printer = None
            upload_rate_mbps = None
            upload_rate_config = None
            upload_rate_source = None
            country = ""

        active_camera = _resolve_camera_settings(cfg, printer_index=active_printer_index) if cfg else _resolve_camera_settings(None)
        printer_video_supported = bool(app.config.get("video_supported", False) and printer is not None)
        show_camera_ffmpeg_warning = bool(
            printer_video_supported
            or (active_camera.get("external") or {}).get("configured")
        )

        request_host, request_port = _split_request_host(request.host)
        nozzle_max_temp = (
            _hotend_nozzle_max_c(cfg, printer_index=active_printer_index)
            if cfg
            else cli.model.HOTEND_STANDARD_NOZZLE_MAX_C
        )

        return render_template(
            "index.html",
            request_host=request_host,
            request_port=request_port,
            nozzle_max_temp=nozzle_max_temp,
            configure=bool(app.config["login"] and printer is not None),
            login_file_path=web.platform.login_path(web.platform.current_platform()),
            anker_config=anker_config,
            config_existing_email=config_existing_email,
            country_codes=json.dumps(cli.countrycodes.country_codes),
            current_country=country,
            video_supported=printer_video_supported,
            printer_video_supported=printer_video_supported,
            camera_features_available=bool(active_camera.get("feature_available")),
            active_camera=active_camera,
            show_camera_ffmpeg_warning=show_camera_ffmpeg_warning,
            ffmpeg_available=_ffmpeg_available(),
            upload_rate_mbps=upload_rate_mbps,
            upload_rate_config=upload_rate_config,
            upload_rate_source=upload_rate_source,
            upload_rate_env=os.getenv("UPLOAD_RATE_MBPS"),
            upload_rate_choices=UPLOAD_RATE_MBPS_CHOICES,
            printer=printer,
            video_profiles=web.service.video.VIDEO_PROFILES,
            video_profile_default=web.service.video.VIDEO_PROFILE_DEFAULT_ID,
            printers=printers_list,
            active_printer_index=active_printer_index,
            printer_index_locked=app.config.get("printer_index_locked", False),
            unsupported_device=app.config.get("unsupported_device", False),
            ankerctl_root=os.path.realpath(ROOT_DIR),
        )


@app.get("/api/health")
def app_api_health():
    """Lightweight liveness probe — always returns 200 OK (no auth required)."""
    return {"status": "ok"}


@app.get("/api/printers")
def app_api_printers():
    """Return list of configured printers and the currently active index."""
    config = app.config["config"]
    with config.open() as cfg:
        printers = []
        if cfg:
            for i, p in enumerate(cfg.printers):
                printers.append({
                    "index": i,
                    "name": p.name,
                    "sn": p.sn,
                    "model": p.model,
                    "ip_addr": p.ip_addr,
                    "supported": p.model not in UNSUPPORTED_PRINTERS,
                })
        return jsonify({
            "printers": printers,
            "active_index": app.config["printer_index"],
            "locked": app.config.get("printer_index_locked", False),
        })


@app.post("/api/printers/lan-search")
def app_api_printers_lan_search():
    """Broadcast LAN search, persist matching printer IPs, and report findings."""
    config = app.config["config"]
    with config.open() as cfg:
        if not cfg or not getattr(cfg, "printers", None):
            return jsonify({"error": "No printers configured"}), 400
        active_index = app.config.get("printer_index", 0)
        active_printer = cfg.printers[active_index] if active_index < len(cfg.printers) else None

    discovered = cli.pppp.lan_search(config, timeout=1.0, dumpfile=app.config.get("pppp_dump"))
    if not discovered:
        return jsonify({
            "error": "No printers responded within timeout. Are you connected to the same network as the printer?",
        }), 404

    active_result = None
    if active_printer:
        for result in discovered:
            if result["duid"] == active_printer.p2p_duid:
                active_result = result
                break

    return jsonify({
        "status": "ok",
        "discovered": discovered,
        "saved_count": sum(1 for item in discovered if item["persisted"]),
        "active_printer": {
            "name": getattr(active_printer, "name", None),
            "duid": getattr(active_printer, "p2p_duid", None),
            "ip_addr": active_result["ip_addr"] if active_result else getattr(active_printer, "ip_addr", ""),
            "updated": bool(active_result),
        },
    })


@app.post("/api/printers/active")
def app_api_set_active_printer():
    """Switch the active printer. Blocked when PRINTER_INDEX env var is set."""
    if app.config.get("printer_index_locked"):
        return jsonify({"error": "Printer selection locked by PRINTER_INDEX environment variable"}), 403

    payload = request.get_json(silent=True) or {}
    new_index = payload.get("index")
    if not isinstance(new_index, int):
        return jsonify({"error": "Missing or invalid 'index' parameter"}), 400

    config = app.config["config"]
    # Serializes concurrent switch requests so register()/unregister() (unlocked
    # in ServiceManager) and the config read-modify-write can't interleave.
    with app.printer_switch_lock:
        with config.open() as cfg:
            if not cfg or new_index < 0 or new_index >= len(cfg.printers):
                return jsonify({"error": f"Printer index {new_index} out of range"}), 400

            # Block switching to an unsupported device (e.g. eufyMake E1 UV printer)
            if cfg.printers[new_index].model in UNSUPPORTED_PRINTERS:
                return jsonify({
                    "error": f"Device {cfg.printers[new_index].model} is not supported by ankerctl"
                }), 403

            printer = cfg.printers[new_index]
            video_supported = printer.model not in PRINTERS_WITHOUT_CAMERA
            unsupported = printer.model in UNSUPPORTED_PRINTERS

        old_index = app.config["printer_index"]
        if new_index == old_index:
            return jsonify({"status": "ok", "message": "Already active"})

        # Update in-memory state
        app.config["printer_index"] = new_index
        app.config["video_supported"] = video_supported
        app.config["unsupported_device"] = unsupported

        # Persist selection to config file
        with config.modify() as cfg:
            cfg.active_printer_index = new_index

        rich_service_manager = (
            hasattr(app.svc, "svcs")
            and hasattr(app.svc, "register")
            and hasattr(app.svc, "unregister")
        )
        if rich_service_manager:
            # Per-printer video/PPPP services stay attached to their own printer so
            # background timelapses can continue even when the UI switches printers.
            register_services(app)
        else:
            restart_all = getattr(app.svc, "restart_all", None)
            if restart_all is not None:
                restart_all(await_ready=False)

    log.info(f"Switched active printer: index {old_index} -> {new_index} ({printer.name})")
    return jsonify({"status": "ok", "printer": {"index": new_index, "name": printer.name, "sn": printer.sn}})


@app.get("/api/version")
def app_api_version():
    """
    Returns the version details of api and server as dictionary

    Returns:
        A dictionary containing version details of api and server
    """
    return {"api": "0.1", "server": "1.9.0", "text": "OctoPrint 1.9.0"}


def _queue_post_reload_flash(message: str, category: str = "info"):
    session["post_reload_flash"] = {"message": message, "category": category}


def _config_import_status_message(action: str, source: str):
    prefix = f"Configuration {action}"
    if source:
        prefix += f" from {source}"

    try:
        with app.config["config"].open() as cfg:
            account = getattr(cfg, "account", None) if cfg else None
            printers = list(getattr(cfg, "printers", []) or []) if cfg else []
    except Exception:
        return prefix + "."

    details = []
    email = getattr(account, "email", "") if account else ""
    if email:
        details.append(f"for {email}")

    if printers:
        printer_count = len(printers)
        label = "printer" if printer_count == 1 else "printers"
        details.append(f"with {printer_count} {label}")

    if details:
        return prefix + " " + " ".join(details) + "."
    return prefix + "."


def _mint_session_for_browser():
    """Sign the browser in after a setup action, but never for API-key clients (SEC-10).

    A request that carried the key itself (X-Api-Key header or ?apikey=) authorises that
    request only; only a browser session (or an install without any key) gets a session.
    """
    if request.headers.get("X-Api-Key") or request.args.get("apikey"):
        return
    _mark_session_authenticated()


@app.post("/api/ankerctl/config/upload")
def app_api_ankerctl_config_upload():
    """
    Handles the uploading of configuration file to Flask server

    Returns:
        A HTML redirect response
    """
    # Check the declared size before touching request.files: Werkzeug would otherwise parse a
    # body of up to MAX_CONTENT_LENGTH into a temporary file first (SEC-06).
    limit = web.config.MAX_LOGIN_FILE_BYTES + 64 * 1024  # file plus multipart framing
    if request.content_length is None or request.content_length > limit:
        return {"error": f"Login file is too large (must be under {web.config.MAX_LOGIN_FILE_BYTES // (1024 * 1024)}MB)"}, 413
    if "login_file" not in request.files:
        return web.util.flash_redirect(url_for('app_root'), "No file found", "danger")
    file = request.files["login_file"]

    try:
        web.config.config_import(file, app.config["config"])
        _mint_session_for_browser()
        _queue_post_reload_flash(_config_import_status_message("imported", "selected login file"), "success")
        return web.util.flash_redirect(_reload_url())
    except web.config.ConfigImportError as err:
        log.exception(f"Config import failed: {err}")
        return web.util.flash_redirect(url_for('app_root'), f"Config import failed: {err}", "danger")
    except Exception as err:
        log.exception(f"Config import failed: {err}")
        return web.util.flash_redirect(url_for('app_root'), "An unexpected error occurred. Check server logs for details.", "danger")


@app.post("/api/ankerctl/config/import-slicer")
def app_api_ankerctl_config_import_slicer():
    """
    Auto-detect and import the active slicer login cache from the local machine.
    """
    login_path = web.platform.autodetect_login_path()
    if not login_path:
        return web.util.flash_redirect(
            url_for('app_root'),
            "Could not auto-detect the slicer cache. Make sure eufyMake Studio is open and signed in, then try again.",
            "danger",
        )

    try:
        with open(login_path, "rb") as fh:
            web.config.config_import(SimpleNamespace(stream=fh), app.config["config"])
        _mint_session_for_browser()
        _queue_post_reload_flash(_config_import_status_message("imported", "open eufyMake Studio"), "success")
        return web.util.flash_redirect(_reload_url())
    except web.config.ConfigImportError as err:
        log.exception(f"Slicer cache import failed: {err}")
        return web.util.flash_redirect(
            url_for('app_root'),
            f"Slicer cache import failed: {err}",
            "danger",
        )
    except Exception as err:
        log.exception(f"Slicer cache import failed: {err}")
        return web.util.flash_redirect(
            url_for('app_root'),
            "An unexpected error occurred while importing from the slicer cache. Check server logs for details.",
            "danger",
        )


@app.post("/api/ankerctl/config/login")
def app_api_ankerctl_config_login():
    form_data = request.form.to_dict()

    for key in ["login_email", "login_password", "login_country"]:
        if key not in form_data:
            return jsonify({"error": f"Error: Missing form entry '{key}'"})

    login_email = (form_data.get("login_email") or "").strip()
    login_country = (form_data.get("login_country") or "").strip().upper()

    if not cli.countrycodes.code_to_country(login_country):
        return jsonify({"error": f"Error: Invalid country code '{login_country}'"})

    try:
        web.config.config_login(
            login_email,
            form_data['login_password'],
            login_country,
            form_data.get('login_captcha_id', ''),
            form_data.get('login_captcha_text', ''),
            app.config["config"],
        )
        _mint_session_for_browser()
        _queue_post_reload_flash(_config_import_status_message("fetched", "AnkerMake server"), "success")
        return jsonify({"redirect": _reload_url()})
    except web.config.ConfigImportError as err:
        if err.captcha:
            return jsonify({"captcha_id": err.captcha["id"], "captcha_url": err.captcha["img"]})
        err_message = str(err)
        log.exception(f"Config login failed: {err_message}")
        return jsonify({"error": f"Login failed: {err_message}"})
    except Exception as err:
        log.exception(f"Config login failed: {err}")
        return jsonify({"error": "An unexpected error occurred while logging in. Check server logs for details."})


def _reload_url():
    """URL of the service reload with a one-time token bound to this session (SEC-12).

    The reload is a GET (ankerctl redirects there after a config import), so it must not be
    triggerable by an <img>, prefetch or foreign link: only URLs issued here carry the token.
    """
    token = secrets.token_urlsafe(16)
    session["reload_token"] = token
    return url_for("app_api_ankerctl_server_reload", token=token)


@app.context_processor
def _inject_reload_url():
    return {"reload_url": _reload_url}


@app.get("/api/ankerctl/server/reload")
def app_api_ankerctl_server_reload():
    """
    Reloads the Flask server

    Returns:
        A HTML redirect response
    """
    expected = session.pop("reload_token", None)
    supplied = request.args.get("token", "")
    if not (expected and supplied and secrets.compare_digest(supplied, expected)):
        return {"error": "Reload link expired or invalid; reload from the Setup page."}, 403
    config = app.config["config"]

    with config.open() as cfg:
        app.config["login"] = bool(cfg)
        if not cfg:
            return web.util.flash_redirect(url_for('app_root'), "No printers found in config", "warning")
        pending_flash = session.pop("post_reload_flash", None)
        if "_flashes" in session:
            session["_flashes"].clear()

        printer_index = app.config.get("printer_index", 0)
        if not 0 <= printer_index < len(cfg.printers):
            # The reloaded config has fewer printers than before; fall back to the first.
            log.warning(
                f"Active printer index {printer_index} is out of range for "
                f"{len(cfg.printers)} configured printer(s); using printer 0"
            )
            printer_index = 0
            app.config["printer_index"] = printer_index
        active_model = cfg.printers[printer_index].model if printer_index < len(cfg.printers) else None
        app.config["video_supported"] = bool(active_model and active_model not in PRINTERS_WITHOUT_CAMERA)
        unsupported = active_model in UNSUPPORTED_PRINTERS
        app.config["unsupported_device"] = unsupported
        if unsupported:
            log.warning(
                f"Active device {active_model} is not supported by ankerctl — "
                "only supported printers will get background MQTT observers."
            )

        # Always reconcile: register_services() is idempotent, adds services for newly
        # added printers and stops those of printers no longer in the config.
        register_services(app)

        try:
            app.svc.restart_all(await_ready=False)
        except Exception as err:
            log.exception(err)
            return web.util.flash_redirect(url_for('app_root'), f"Ankerctl could not be reloaded: {err}", "danger")

        if pending_flash and pending_flash.get("message"):
            return web.util.flash_redirect(
                url_for('app_root'),
                pending_flash["message"],
                pending_flash.get("category", "success"),
            )
        return web.util.flash_redirect(url_for('app_root'), "Ankerctl reloaded successfully", "success")


@app.post("/api/files/local")
def app_api_files_local():
    """
    Handles the uploading of files to Flask server

    Returns:
        A dictionary containing file details
    """
    user_name = request.headers.get("User-Agent", "ankerctl").split(url_for('app_root'))[0]

    try:
        no_act = not cli.util.parse_http_bool(request.form.get("print", "false"))
    except ValueError:
        return {"error": "Invalid value for 'print' field"}, 400

    fd = request.files["file"]
    # Snapshot the requested printer index at request time so the upload targets
    # the page's printer even if another tab switches the global active printer.
    printer_index = _requested_printer_index()

    # Upload-only requests are harmless during a print; only block requests
    # that would start a new print on top of the active job.
    if not no_act:
        try:
            with borrow_mqtt(printer_index) as mqtt:
                if mqtt is None:
                    raise ServiceUnavailableError("no MQTT service for this printer")
                if mqtt.is_printing or mqtt.has_pending_print_start or mqtt.is_preparing_print:
                    return {"error": "Printer is already busy with another print job"}, 409
        except ServiceUnavailableError as err:
            log.warning(f"Upload with print refused: {err}")
            # Shown by slicers such as PrusaSlicer and OrcaSlicer.
            cli.util.http_abort(
                503,
                "Print not started: the printer's status is unavailable (no MQTT connection), "
                "so ankerctl cannot check that the printer is idle.\n"
                "\n"
                "Upload the file without printing and start it on the printer.",
            )

    with app.config["config"].open() as cfg:
        rate_limit_mbps, rate_limit_source = cli.util.resolve_upload_rate_mbps_with_source(cfg)

    with app.svc.borrow("filetransfer") as ft:
        try:
            ft.send_file(fd, user_name, rate_limit_mbps=rate_limit_mbps, start_print=not no_act, printer_index=printer_index)
        except ConnectionError as E:
            log.error(f"Connection error: {E}")
            # This message will be shown in i.e. PrusaSlicer, so attempt to
            # provide a readable explanation.
            cli.util.http_abort(
                503,
                "Cannot connect to printer!\n" \
                "\n" \
                "Please verify that printer is online, and on the same network as ankerctl."
            )

    return {
        "status": "ok",
        "upload_rate_mbps": rate_limit_mbps,
        "upload_rate_source": rate_limit_source,
    }


@app.get("/api/files/printer")
def app_api_files_printer():
    printer_index = _requested_printer_index()
    source = str(request.args.get("source", "onboard") or "onboard").strip().lower()
    if source not in {"onboard", "usb"}:
        return {"error": "Invalid storage source"}, 400
    raw_value = request.args.get("value")
    source_value = None
    if raw_value not in (None, ""):
        try:
            source_value = int(raw_value)
        except ValueError:
            return {"error": "value must be an integer"}, 400

    result, error = _probe_printer_storage_files(source=source, source_value=source_value, printer_index=printer_index)
    if error:
        payload, status = error
        return payload, status

    resolved_source = "onboard" if result["source_value"] == 1 else source
    files = []
    for entry in result["files"]:
        item = dict(entry)
        item["thumbnail_url"] = url_for(
            "app_api_files_printer_thumbnail",
            path=item.get("path", ""),
            source=resolved_source,
            printer_index=printer_index,
        )
        files.append(item)

    return {
        "status": "ok",
        "source": resolved_source,
        "source_value": result["source_value"],
        "reply_count": result["reply_count"],
        "files": files,
    }


@app.get("/api/files/printer/thumbnail")
def app_api_files_printer_thumbnail():
    printer_index = _requested_printer_index()
    source = str(request.args.get("source", "") or "").strip().lower() or None
    try:
        file_path, _ = _validate_printer_storage_path(request.args.get("path"), source=source)
    except ValueError as exc:
        return {"error": str(exc)}, 400

    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        preview_url = mqtt.get_cached_stored_file_preview_url(file_path)
        if not preview_url:
            allow_probe = not (mqtt.is_printing or mqtt.has_pending_print_start or mqtt.is_preparing_print)
            preview_url = mqtt.get_stored_file_preview_url(file_path, allow_probe=allow_probe)

    if not preview_url:
        return {"error": "Thumbnail not available for this stored file"}, 404

    return _proxy_preview_image_response(preview_url)


@app.post("/api/files/printer/print")
def app_api_files_printer_print():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}
    source = str(payload.get("source", "") or "").strip().lower() or None
    if source is not None and source not in {"onboard", "usb"}:
        return {"error": "Invalid storage source"}, 400

    try:
        file_path, inferred_source = _validate_printer_storage_path(payload.get("path"), source=source)
    except ValueError as exc:
        return {"error": str(exc)}, 400

    with borrow_mqtt(printer_index) as mqtt:
        if mqtt.is_printing or mqtt.has_pending_print_start or mqtt.is_preparing_print:
            return {"error": "Printer is already busy with another print job"}, 409
        started = mqtt.start_stored_file(file_path)

    if not started:
        return {
            "error": (
                "Selected file preview loaded, but the printer did not confirm the job start. "
                "Stored-file launching is still incomplete for this firmware."
            )
        }, 504

    return {
        "status": "ok",
        "source": inferred_source,
        "path": file_path,
        "name": os.path.basename(file_path),
    }


@app.post("/api/ankerctl/config/upload-rate")
def app_api_ankerctl_config_upload_rate():
    config = app.config["config"]
    if "upload_rate_mbps" not in request.form:
        return {"error": "upload_rate_mbps missing"}, 400

    try:
        rate_limit_mbps = int(request.form["upload_rate_mbps"])
    except ValueError:
        return {"error": "upload_rate_mbps must be an integer"}, 400

    if rate_limit_mbps not in UPLOAD_RATE_MBPS_CHOICES:
        return {"error": f"upload_rate_mbps must be one of {', '.join(map(str, UPLOAD_RATE_MBPS_CHOICES))}"}, 400

    with config.modify() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        cfg.upload_rate_mbps = rate_limit_mbps

    with config.open() as cfg:
        effective_rate_mbps, effective_rate_source = cli.util.resolve_upload_rate_mbps_with_source(cfg)

    return {
        "status": "ok",
        "upload_rate_mbps": rate_limit_mbps,
        "effective_upload_rate_mbps": effective_rate_mbps,
        "effective_upload_rate_source": effective_rate_source,
    }


# Write-only secrets in settings responses (SEC-14): GET returns this placeholder and a *_set
# flag; a POST carrying the placeholder back keeps the stored value.
_SECRET_MASK = "********"
_HA_SECRET_FIELDS = ("mqtt_password", "ha_token")
_APPRISE_SECRET_FIELDS = ("key",)


def _mask_secrets(data, fields):
    out = dict(data or {})
    for field in fields:
        out[f"{field}_set"] = bool(out.get(field))
        if out.get(field):
            out[field] = _SECRET_MASK
    return out


def _drop_masked_secrets(payload, fields):
    return {k: v for k, v in payload.items() if not (k in fields and v == _SECRET_MASK)}


@app.get("/api/notifications/settings")
def app_api_notifications_settings():
    config = app.config["config"]
    with config.open() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        apprise_config = _resolve_apprise(cfg)

    return {"apprise": _mask_secrets(apprise_config, _APPRISE_SECRET_FIELDS)}


@app.post("/api/notifications/settings")
def app_api_notifications_settings_update():
    config = app.config["config"]
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"error": "Invalid JSON payload"}, 400

    apprise_payload = payload.get("apprise") if "apprise" in payload else payload
    if not isinstance(apprise_payload, dict):
        return {"error": "Invalid apprise payload"}, 400
    apprise_payload = _drop_masked_secrets(apprise_payload, _APPRISE_SECRET_FIELDS)

    with config.modify() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        notifications = _resolve_notifications(cfg)
        apprise_config = _resolve_apprise(cfg)
        apprise_config = _deep_update(apprise_config, apprise_payload)
        apprise_config = merge_dict_defaults(apprise_config, default_apprise_config())
        notifications["apprise"] = apprise_config
        cfg.notifications = notifications

    return {"status": "ok", "apprise": _mask_secrets(apprise_config, _APPRISE_SECRET_FIELDS)}


@app.post("/api/notifications/test")
def app_api_notifications_test():
    config = app.config["config"]
    payload = request.get_json(silent=True)
    apprise_payload = None
    if isinstance(payload, dict):
        apprise_payload = payload.get("apprise") if "apprise" in payload else payload
        if apprise_payload is not None and not isinstance(apprise_payload, dict):
            return {"error": "Invalid apprise payload"}, 400
        if isinstance(apprise_payload, dict):
            apprise_payload = _drop_masked_secrets(apprise_payload, _APPRISE_SECRET_FIELDS)

    with config.open() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        apprise_config = _resolve_apprise(cfg)

    if apprise_payload is not None:
        apprise_config = _deep_update(apprise_config, apprise_payload)
        apprise_config = merge_dict_defaults(apprise_config, default_apprise_config())

    # Use explicit settings for snapshot generation test
    from web.notifications import AppriseNotifier
    notifier = AppriseNotifier(config, settings=apprise_config)
    attachments, cleanup = notifier.build_attachments()

    try:
        client = AppriseClient(apprise_config)
        # Manually send via _post to bypass event checks for testing
        ok, message = client._post("Ankerctl Test", "Test notification sent from ankerctl settings page.", attachments=attachments)
    finally:
        notifier.cleanup_attachments(cleanup)
    if ok:
        return {"status": "ok", "message": message}
    return {"error": message}, 400


def _enrich_camera_integration(camera_config, printer_index):
    integration = dict(camera_config.get("integration") or {})
    ffmpeg_path = _ffmpeg_path()
    integration["ffmpeg_available"] = bool(ffmpeg_path)
    api_key = app.config.get("api_key")
    integration["api_key_required"] = bool(api_key)
    base = request.host_url.rstrip("/")
    pi = int(printer_index)
    suffix = f"?printer_index={pi}"
    if api_key:
        # A placeholder, never the key: these URLs are shown for copying into Home Assistant
        # or Frigate, and a settings response must not hand out the master key (SEC-08).
        suffix += "&apikey=YOUR_API_KEY"
    integration["stream_url"] = f"{base}/api/camera/stream{suffix}"
    integration["snapshot_url"] = f"{base}/api/snapshot{suffix}"
    if camera_config.get("printer_supported") and camera_config.get("external_configured"):
        integration["printer_stream_url"] = f"{base}/api/camera/stream{suffix}&source=printer"
        integration["external_stream_url"] = f"{base}/api/camera/stream{suffix}&source=external"
    else:
        integration["printer_stream_url"] = None
        integration["external_stream_url"] = None
    return {**camera_config, "integration": integration}


@app.get("/api/settings/camera")
def app_api_settings_camera():
    config = app.config["config"]
    printer_index = _requested_printer_index()
    with config.open() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        camera_config = _resolve_camera_settings(cfg, printer_index=printer_index)
    return {"camera": _enrich_camera_integration(camera_config, printer_index)}


@app.post("/api/settings/camera")
def app_api_settings_camera_update():
    config = app.config["config"]
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"error": "Invalid JSON payload"}, 400

    camera_payload = payload.get("camera") if "camera" in payload else payload
    if not isinstance(camera_payload, dict):
        return {"error": "Invalid camera payload"}, 400

    printer_index = _requested_printer_index()
    with config.modify() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        try:
            camera_config = web.camera.update_camera_settings(cfg, printer_index, camera_payload)
        except ValueError as exc:
            return {"error": str(exc)}, 400

    return {"status": "ok", "camera": _enrich_camera_integration(camera_config, printer_index)}


@app.post("/api/settings/launcher-bat")
def app_api_settings_launcher_bat():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"error": "Invalid JSON payload"}, 400

    install_dir = payload.get("install_dir")
    try:
        script = _build_windows_launcher_bat(install_dir)
    except ValueError as exc:
        return {"error": str(exc)}, 400

    return Response(
        script,
        mimetype="text/plain",
        headers={
            "Content-Disposition": 'attachment; filename="ankerctl-launcher.bat"',
        },
    )


@app.get("/api/settings/timelapse")
def app_api_settings_timelapse():
    config = app.config["config"]
    printer_index = _requested_printer_index()
    with config.open() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        timelapse_config = web.timelapse_settings.resolve_timelapse_settings(
            cfg,
            printer_index=printer_index,
        )
    return {"timelapse": timelapse_config}


@app.post("/api/settings/timelapse")
def app_api_settings_timelapse_update():
    config = app.config["config"]
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"error": "Invalid JSON payload"}, 400

    tl_payload = payload.get("timelapse") if "timelapse" in payload else payload
    if not isinstance(tl_payload, dict):
        return {"error": "Invalid timelapse payload"}, 400

    with config.modify() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        try:
            new_config = web.timelapse_settings.update_timelapse_settings(
                cfg,
                printer_index,
                tl_payload,
                config_root=getattr(config, "config_root", None),
            )
        except ValueError as exc:
            return {"error": str(exc)}, 400

    # Reload all printer-local timelapse helpers.
    for _, mqtt in iter_mqtt_services():
        if mqtt and mqtt.timelapse:
            mqtt.timelapse.reload_config(config)

    return {"status": "ok", "timelapse": new_config}


@app.get("/api/settings/mqtt")
def app_api_settings_mqtt():
    config = app.config["config"]
    with config.open() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        ha_config = cli.model.merge_dict_defaults(
            getattr(cfg, "home_assistant", {}),
            cli.model.default_home_assistant_config()
        )
    return {"home_assistant": _mask_secrets(ha_config, _HA_SECRET_FIELDS)}


@app.post("/api/settings/mqtt")
def app_api_settings_mqtt_update():
    config = app.config["config"]
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"error": "Invalid JSON payload"}, 400

    ha_payload = payload.get("home_assistant") if "home_assistant" in payload else payload
    if not isinstance(ha_payload, dict):
        return {"error": "Invalid home_assistant payload"}, 400
    ha_payload = _drop_masked_secrets(ha_payload, _HA_SECRET_FIELDS)

    if "mqtt_port" in ha_payload:
        try:
            mqtt_port = int(ha_payload["mqtt_port"])
        except (TypeError, ValueError):
            return {"error": "mqtt_port must be an integer"}, 400
        if not (1 <= mqtt_port <= 65535):
            return {"error": "mqtt_port must be between 1 and 65535"}, 400
        ha_payload["mqtt_port"] = mqtt_port

    with config.modify() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        
        current = cli.model.merge_dict_defaults(
            getattr(cfg, "home_assistant", {}),
            cli.model.default_home_assistant_config()
        )
        new_config = _deep_update(current, ha_payload)
        cfg.home_assistant = new_config

    # Reload all printer-local Home Assistant bridges.
    for _, mqtt in iter_mqtt_services():
        if mqtt and mqtt.ha:
            mqtt.ha.reload_config(config)

    return {"status": "ok", "home_assistant": _mask_secrets(new_config, _HA_SECRET_FIELDS)}


@app.get("/api/settings/filament-service")
def app_api_settings_filament_service():
    config = app.config["config"]
    printer_index = _requested_printer_index()
    with config.open() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        filament_config = _normalize_filament_service_settings(
            _resolve_filament_service_settings(cfg), printer_index=printer_index, cfg=cfg
        )
        filament_config["all_metal_hotend"] = _hotend_all_metal_enabled(cfg, printer_index)
        filament_config["nozzle_max_temp"] = _hotend_nozzle_max_c(cfg, printer_index=printer_index)
    return {"filament_service": filament_config}


@app.post("/api/settings/filament-service")
def app_api_settings_filament_service_update():
    config = app.config["config"]
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return {"error": "Invalid JSON payload"}, 400

    fs_payload = payload.get("filament_service") if "filament_service" in payload else payload
    if not isinstance(fs_payload, dict):
        return {"error": "Invalid filament_service payload"}, 400

    printer_index = _requested_printer_index()
    all_metal_hotend = None
    if "all_metal_hotend" in fs_payload:
        all_metal_hotend = _filament_service_bool(fs_payload.pop("all_metal_hotend"))
    if "allow_legacy_swap" in fs_payload:
        fs_payload["allow_legacy_swap"] = _filament_service_bool(fs_payload["allow_legacy_swap"])
    if "manual_swap_preheat_temp_c" in fs_payload:
        try:
            fs_payload["manual_swap_preheat_temp_c"] = int(fs_payload["manual_swap_preheat_temp_c"])
        except (TypeError, ValueError):
            return {"error": "manual_swap_preheat_temp_c must be an integer"}, 400
    for key in ("quick_move_length_mm", "swap_prime_length_mm", "swap_unload_length_mm", "swap_load_length_mm"):
        if key in fs_payload:
            try:
                fs_payload[key] = _filament_service_length({key: fs_payload[key]}, key)
            except ValueError as exc:
                return {"error": str(exc)}, 400
    if "swap_home_pause_s" in fs_payload:
        try:
            fs_payload["swap_home_pause_s"] = _filament_service_seconds(fs_payload, "swap_home_pause_s")
        except ValueError as exc:
            return {"error": str(exc)}, 400

    with config.modify() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400

        current = _resolve_filament_service_settings(cfg)
        new_config = _deep_update(current, fs_payload)
        if all_metal_hotend is not None:
            printer_sn = _printer_sn(cfg, printer_index)
            if not printer_sn:
                return {"error": "No printer at requested printer_index"}, 400
            per_printer = new_config.get("per_printer")
            if not isinstance(per_printer, dict):
                per_printer = {}
            entry = per_printer.get(printer_sn)
            entry = dict(entry) if isinstance(entry, dict) else {}
            entry["all_metal_hotend"] = all_metal_hotend
            per_printer[printer_sn] = entry
            new_config["per_printer"] = per_printer
        # Assign before normalizing so the manual-swap clamp sees an
        # all_metal_hotend value changed in this same request.
        cfg.filament_service = new_config
        new_config = _normalize_filament_service_settings(new_config, printer_index=printer_index, cfg=cfg)
        cfg.filament_service = new_config
        response_all_metal = _hotend_all_metal_enabled(cfg, printer_index)
        response_nozzle_max = _hotend_nozzle_max_c(cfg, printer_index=printer_index)

    result = dict(new_config)
    result["all_metal_hotend"] = response_all_metal
    result["nozzle_max_temp"] = response_nozzle_max
    return {"status": "ok", "filament_service": result}


@app.get("/api/settings/filament-service/advanced")
def app_api_settings_filament_service_advanced():
    config_data, path, created = _ensure_filament_swap_advanced_config()
    return {
        "status": "ok",
        "path": str(path) if path else None,
        "created": created,
        "config": config_data,
    }


@app.post("/api/settings/filament-service/advanced/open")
def app_api_settings_filament_service_advanced_open():
    # Launching a desktop program on the server is only meaningful for someone sitting at it:
    # refuse proxied or remote requests (SEC-11). They can edit the returned config instead.
    if request.remote_addr not in ("127.0.0.1", "::1") or request.headers.get("X-Forwarded-For"):
        return {"error": "Opening files on the server is only available from the server itself; "
                         "edit filament_swap_commands.json in the ankerctl config directory."}, 403
    config_data, path, created = _ensure_filament_swap_advanced_config()
    if path is None:
        return {"error": "No local config path is available for advanced filament swap commands"}, 500

    try:
        opened = _open_file_with_default_app(path)
    except OSError as exc:
        return _internal_error(exc, "Could not open the advanced filament swap command config")

    if not opened:
        return {"error": f"No system file opener found. Edit this file manually: {path}"}, 500

    return {
        "status": "ok",
        "path": str(path),
        "created": created,
        "config": config_data,
    }


# G-code commands unsafe while a print is active: motion, homing, levelling, positioning
# mode, motor disable, emergency stop and EEPROM factory reset.
_UNSAFE_GCODES = {("G", n) for n in (0, 1, 2, 3, 28, 29, 90, 91, 92)} | {("M", n) for n in (18, 84, 112, 502)}
# Optional line number, then the command letter and number; Marlin accepts zero padding
# (G01) and no space before the first parameter (G1X10), so match on the parsed code (SEC-13).
# Fail closed: Marlin skips spaces between the letter and the number (G 28), and whatever
# follows the number (a subcode such as G28.1, a bare "G28.", junk) still runs the base
# command. \d+ is greedy, so G280 stays G280; only the first command on a line runs.
_GCODE_COMMAND_RE = re.compile(r"^\s*(?:N\s*\d+\s*)?([GM])\s*(\d+)(?:\.\d*)?(.*)$", re.IGNORECASE)
_M420_DISABLE_RE = re.compile(r"S\s*[+-]?(?:0+(?:\.0*)?|\.0+)(?![\d.])", re.IGNORECASE)


def _gcode_strip_comments(line):
    """The command text Marlin sees: a "(" comment runs to the first ")" (no nesting) or the end
    of the line and is dropped without a gap (G(x)28 is G28), and only outside one do ";"
    (comment) and "*" (checksum) end the line."""
    out = []
    in_paren = False
    for ch in line:
        if in_paren:
            in_paren = ch != ")"
        elif ch == "(":
            in_paren = True
        elif ch in ";*":
            break
        else:
            out.append(ch)
    return "".join(out)


def _gcode_unsafe_while_printing(line):
    code = _gcode_strip_comments(line)
    m = _GCODE_COMMAND_RE.match(code)
    if not m:
        return False
    letter, number, rest = m.group(1).upper(), int(m.group(2)), m.group(3)
    if (letter, number) in _UNSAFE_GCODES:
        return True
    # M420 S0 disables bed-mesh compensation mid-print; M420 V (query) is harmless and used
    # by the bed-leveling feature, so only the disable form is blocked.
    return (letter, number) == ("M", 420) and bool(_M420_DISABLE_RE.search(rest))


@app.post("/api/printer/gcode")
def app_api_printer_gcode():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True)
    if not payload or "gcode" not in payload:
        return {"error": "Missing gcode"}, 400

    gcode = payload["gcode"]
    if not isinstance(gcode, str):
        return {"error": "gcode must be a string"}, 400

    lines = cli.util.normalize_gcode_lines(gcode)
    if not lines:
        return {"error": "No executable gcode lines found"}, 400
    if len(lines) > GCODE_CONSOLE_MAX_LINES:
        return {
            "error": (
                f"Too many gcode lines ({len(lines)}); use the file upload/print "
                f"feature for larger jobs (max {GCODE_CONSOLE_MAX_LINES} lines here)"
            )
        }, 400

    normalized_gcode = "\n".join(lines)

    with borrow_mqtt(printer_index) as mqtt:
        if mqtt.is_printing:
            unsafe = [l for l in lines if _gcode_unsafe_while_printing(l)]
            if unsafe:
                return {"error": "Motion commands blocked while printing"}, 409
        mqtt.send_gcode(normalized_gcode)

    return {"status": "ok"}


@app.post("/api/printer/home")
def app_api_printer_home():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}
    axis = str(payload.get("axis", "all")).lower()
    if axis not in {"all", "xy", "z"}:
        return {"error": "Invalid home axis"}, 400

    with borrow_mqtt(printer_index) as mqtt:
        if mqtt.is_printing:
            return {"error": "Motion commands blocked while printing"}, 409
        mqtt.send_home(axis)

    return {"status": "ok", "axis": axis}


@app.post("/api/printer/control")
def app_api_printer_control():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True)
    if not payload or "value" not in payload:
        return {"error": "Missing value"}, 400

    try:
        value = int(payload["value"])
    except (ValueError, TypeError):
        return {"error": "Value must be an integer"}, 400
    if value not in {0, 2, 3, 4}:
        return {"error": "Invalid control value"}, 400

    with borrow_mqtt(printer_index) as mqtt:
        if value == 0 and not (
            mqtt.is_printing
            or mqtt.has_pending_print_start
            or mqtt.is_preparing_print
        ):
            return {"error": "No active print to restart"}, 409
        mqtt.send_print_control(value)

    return {"status": "ok"}


@app.post("/api/printer/autolevel")
def app_api_printer_autolevel():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if mqtt.is_printing:
            return {"error": "Auto-leveling blocked while printing"}, 409
        mqtt.send_auto_leveling()
    return {"status": "ok"}


@app.post("/api/mqtt/reconnect")
def app_api_mqtt_reconnect():
    """Cancel MQTT reconnect back-off and attempt connection immediately."""
    printer_index = _requested_printer_index()
    mqtt_svc = get_mqtt_service(printer_index)
    if mqtt_svc is None:
        return jsonify({"status": "no_service"}), 404
    if hasattr(mqtt_svc, "reset_reconnect_backoff"):
        mqtt_svc.reset_reconnect_backoff()
    return jsonify({"status": "ok"})


@app.get("/api/printer/z-offset")
def app_api_printer_z_offset():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        state = mqtt.get_z_offset_state()
        if not state.get("available"):
            try:
                state = mqtt.refresh_z_offset(timeout=Z_OFFSET_REFRESH_TIMEOUT_S)
            except TimeoutError:
                state = mqtt.get_z_offset_state()
        return {
            "status": "ok",
            "z_offset": _serialize_z_offset_state(state),
        }


@app.post("/api/printer/z-offset/refresh")
def app_api_printer_z_offset_refresh():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        try:
            state = mqtt.refresh_z_offset(timeout=Z_OFFSET_REFRESH_TIMEOUT_S)
        except TimeoutError as exc:
            return {"error": str(exc)}, 504
        return {
            "status": "ok",
            "message": f"Read live Z-offset {state['mm']:.2f} mm from MQTT 1021.",
            "z_offset": _serialize_z_offset_state(state),
        }


@app.post("/api/printer/z-offset")
def app_api_printer_z_offset_set():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True)
    try:
        target_mm = _parse_z_offset_mm(payload, "target_mm")
    except ValueError as exc:
        return {"error": str(exc)}, 400

    with borrow_mqtt(printer_index) as mqtt:
        try:
            return _set_printer_z_offset(mqtt, target_mm)
        except ValueError as exc:
            return {"error": str(exc)}, 400
        except TimeoutError as exc:
            return {"error": str(exc)}, 504


@app.post("/api/printer/z-offset/nudge")
def app_api_printer_z_offset_nudge():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True)
    try:
        delta_mm = _parse_z_offset_mm(payload, "delta_mm")
    except ValueError as exc:
        return {"error": str(exc)}, 400

    with borrow_mqtt(printer_index) as mqtt:
        try:
            current = mqtt.refresh_z_offset(timeout=Z_OFFSET_REFRESH_TIMEOUT_S)
            target_mm = round(current["mm"] + delta_mm, 2)
            result = _set_printer_z_offset(mqtt, target_mm, current=current)
            result["nudge"] = {
                "mm": delta_mm,
                "display": f"{delta_mm:+.2f} mm",
            }
            return result
        except ValueError as exc:
            return {"error": str(exc)}, 400
        except TimeoutError as exc:
            return {"error": str(exc)}, 504


def _read_bed_leveling_grid(printer_index=None):
    """Read the bilinear bed leveling grid from the printer via M420 V.

    Opens a short-lived MQTT connection, sends M420 V with a 4-second
    drain window, parses BL-Grid lines from the combined response, and
    returns the grid as a 2-D JSON array together with min/max statistics.

    Returns:
        (data_dict, None) on success where data_dict contains grid/min/max/rows/cols.
        (None, (error_dict, http_status)) on failure.
    """
    import re
    import cli.mqtt as cli_mqtt

    config = app.config.get("config")
    if not config:
        return None, ({"error": "No configuration loaded"}, 503)

    with config.open() as cfg:
        if not cfg:
            return None, ({"error": "No printers configured"}, 503)

    printer_index = _service_printer_index(printer_index)
    insecure = app.config.get("insecure", False)

    try:
        client = cli_mqtt.mqtt_open(config, printer_index, insecure)
    except Exception as exc:
        log.warning(f"bed-leveling: MQTT connect failed: {exc}")
        return None, ({"error": f"MQTT connection failed: {exc}"}, 503)

    try:
        msgs = cli_mqtt.mqtt_gcode_dump(client, "M420 V", collect_window=4.0)
    except Exception as exc:
        log.warning(f"bed-leveling: gcode dump failed: {exc}")
        return None, ({"error": f"GCode dump failed: {exc}"}, 503)
    finally:
        _disconnect_mqtt_client(client)

    # Combine all resData fields into one text block for parsing
    combined = "\n".join(
        msg.get("resData", "") for msg in msgs if isinstance(msg, dict)
    )

    # Parse lines like: " BL-Grid-0 -0.767 -0.642 ..."
    bl_pattern = re.compile(r"BL-Grid-\d+\s+([-\d.\s]+)")
    grid = []
    for line in combined.splitlines():
        match = bl_pattern.search(line)
        if match:
            try:
                values = [float(v) for v in match.group(1).split() if v]
            except ValueError:
                # Truncated MQTT responses can glue values together (e.g. "-0.767-0.642")
                log.warning(f"bed-leveling: could not parse grid row: {line!r}")
                continue
            if values:
                grid.append(values)

    if not grid:
        log.warning("bed-leveling: no BL-Grid data found in MQTT response")
        return None, ({"error": "No bed leveling data received from printer"}, 504)

    all_values = [v for row in grid for v in row]
    data = {
        "grid": grid,
        "min": min(all_values),
        "max": max(all_values),
        "rows": len(grid),
        "cols": max(len(row) for row in grid),
        "printer_index": printer_index,
    }

    # Persist grid to log directory as a timestamped, printer-scoped .bed file
    if _log_dir:
        bed_dir = os.path.join(_log_dir, "bed_leveling")
        try:
            from datetime import datetime
            os.makedirs(bed_dir, exist_ok=True)
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            bed_path = os.path.join(bed_dir, f"{ts}_p{printer_index}.bed")
            with open(bed_path, "w") as f:
                json.dump(data, f)
            log.info(f"bed-leveling: saved grid to {bed_path}")
        except Exception as exc:
            log.warning(f"bed-leveling: could not save grid: {exc}")

    return data, None


_PRINTER_REPORT_COMMANDS = {
    "firmware": {
        "label": "Firmware / Capabilities",
        "gcode": "M115",
        "window": 2.0,
        "drain": 2,
    },
    "settings": {
        "label": "Stored Settings",
        "gcode": "M503",
        "window": 4.0,
        "drain": 8,
    },
    "probe_offset": {
        "label": "Probe Offset",
        "gcode": "M851",
        "window": 2.0,
        "drain": 2,
    },
    "babystep": {
        "label": "Babystep / Z-Offset",
        "gcode": "M290 R",
        "window": 2.0,
        "drain": 2,
    },
    "bed_mesh": {
        "label": "Bed Mesh",
        "gcode": "M420 V",
        "window": 4.0,
        "drain": 6,
    },
}


_SUMMARY_COMMAND_GROUPS = {
    "leveling": ("M851", "M420", "M290"),
    "motion": ("M201", "M203", "M204", "M205", "M206"),
    "thermal": ("M301", "M145"),
    "motors": ("M907",),
    "tooling": ("M218",),
}


def _disconnect_mqtt_client(client):
    mqtt_client = getattr(client, "_mqtt", None)
    if mqtt_client is None:
        return
    try:
        mqtt_client.disconnect()
    except Exception as exc:
        log.debug(f"MQTT client disconnect failed: {exc}")


def _probe_printer_storage_files(source="onboard", source_value=None, timeout=5.0, collect_window=1.0, printer_index=None):
    config = app.config.get("config")
    if not config:
        return None, ({"error": "No configuration loaded"}, 503)

    with config.open() as cfg:
        if not cfg:
            return None, ({"error": "No printers configured"}, 503)

    try:
        source_value = cli.mqtt.mqtt_file_list_source_value(source=source, value=source_value)
    except (TypeError, ValueError):
        return None, ({"error": "Invalid storage source"}, 400)

    printer_index = _service_printer_index(printer_index)
    insecure = app.config.get("insecure", False)

    client = None
    try:
        client = cli.mqtt.mqtt_open(config, printer_index, insecure)
        result = cli.mqtt.mqtt_file_list_probe(
            client,
            source=source,
            source_value=source_value,
            timeout=timeout,
            collect_window=collect_window,
        )
    except Exception as exc:
        log.warning(f"storage-file-list: MQTT probe failed: {exc}")
        return None, ({"error": f"MQTT storage probe failed: {exc}"}, 503)
    finally:
        if client is not None:
            _disconnect_mqtt_client(client)

    if not result.get("replies"):
        return None, ({"error": f"No response from printer for storage source '{source}'"}, 504)

    return result, None


def _validate_printer_storage_path(file_path, source=None):
    if not isinstance(file_path, str) or not file_path.strip():
        raise ValueError("Stored file path is required")

    normalized_path = file_path.strip()
    inferred_source = cli.mqtt.infer_storage_source_from_path(normalized_path)
    if inferred_source not in {"onboard", "usb"}:
        raise ValueError("Unsupported stored file path")

    if source is not None and inferred_source != source:
        raise ValueError(f"Stored file path does not match source '{source}'")

    return normalized_path, inferred_source


_PREVIEW_MAX_BYTES = 5 * 1024 * 1024


def _sniff_image_type(data):
    """Return the image MIME type from magic bytes, or None for anything else."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def _fetch_remote_image(preview_url, timeout=10.0):
    from urllib.error import HTTPError, URLError
    from urllib.request import Request, build_opener

    from web.lib.outbound import BlockedURL, ValidatingRedirectHandler, check_untrusted_url

    preview_url = str(preview_url or "").strip()
    try:
        # The preview URL comes from printer MQTT payloads: public http(s) targets only, and
        # every redirect hop is re-checked (SEC-03).
        check_untrusted_url(preview_url)
    except BlockedURL as exc:
        raise ValueError(f"Invalid preview URL: {exc}") from exc

    request_obj = Request(preview_url, headers={"User-Agent": "ankerctl"})
    opener = build_opener(ValidatingRedirectHandler(check_untrusted_url))
    try:
        with opener.open(request_obj, timeout=timeout) as remote:
            data = remote.read(_PREVIEW_MAX_BYTES + 1)
    except HTTPError as exc:
        raise RuntimeError(f"Preview image request failed with HTTP {exc.code}") from exc
    except URLError as exc:
        raise RuntimeError(f"Preview image request failed: {exc.reason}") from exc
    except BlockedURL as exc:
        raise RuntimeError(f"Preview image redirect refused: {exc}") from exc
    if len(data) > _PREVIEW_MAX_BYTES:
        raise RuntimeError("Preview image is too large")
    # The type comes from the bytes, never from the remote's Content-Type header: an upstream
    # answering text/html or image/svg+xml must not get script run on this origin (SEC-01).
    content_type = _sniff_image_type(data)
    if content_type is None:
        raise RuntimeError("Preview is not a PNG, JPEG, GIF or WebP image")
    return data, content_type


def _proxy_preview_image_response(preview_url):
    try:
        data, content_type = _fetch_remote_image(preview_url)
    except ValueError as exc:
        return {"error": str(exc)}, 400
    except RuntimeError as exc:
        return {"error": str(exc)}, 502

    response = Response(data, mimetype=content_type)
    response.headers["Cache-Control"] = "private, max-age=600"
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Content-Security-Policy"] = "default-src 'none'; sandbox"
    return response


def _clean_printer_report_output(raw_output):
    import re

    if not raw_output:
        return ""

    text = re.sub(r"\x1b\[[0-9;]*m", "", raw_output).replace("\r", "\n")
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped == "ok" or stripped.startswith("+ringbuf") or stripped == "+rin":
            continue
        if stripped.startswith("Unknown com") or (stripped.startswith("X:") and "Count" in stripped):
            continue
        lines.append(stripped)
    return "\n".join(lines)


def _collect_printer_gcode_output(client, gcode, *, window, drain):
    import cli.mqtt as cli_mqtt

    chunks = []
    msgs = cli_mqtt.mqtt_gcode_dump(client, gcode, collect_window=window)
    if not msgs:
        raise TimeoutError(f"No response from printer for {gcode}")

    for msg in msgs:
        chunks.append(msg.get("resData", ""))

    for probe_num in range(max(0, int(drain))):
        time.sleep(0.3)
        probe_msgs = cli_mqtt.mqtt_gcode_dump(client, "M114", collect_window=1.0)
        if not probe_msgs:
            break
        chunk = probe_msgs[0].get("resData", "")
        chunks.append(chunk)
        ringbuf_pos = probe_msgs[0].get("resLen", 0)
        if probe_num > 0 and ringbuf_pos <= 64 and "echo:" not in chunk and "z1:" not in chunk:
            break

    raw_output = "".join(chunks)
    cleaned_output = _clean_printer_report_output(raw_output)
    return {
        "raw_output": raw_output,
        "cleaned_output": cleaned_output,
        "chunks": chunks,
        "chunk_count": len(chunks),
    }


def _read_printer_report(name, printer_index=None, client=None):
    import cli.mqtt as cli_mqtt

    if name not in _PRINTER_REPORT_COMMANDS:
        raise KeyError(name)

    report = _PRINTER_REPORT_COMMANDS[name]
    owns_client = client is None

    if owns_client:
        config = app.config.get("config")
        if not config:
            raise ConnectionError("No configuration loaded")
        printer_index = _service_printer_index(printer_index)
        insecure = app.config.get("insecure", False)

    try:
        if owns_client:
            client = cli_mqtt.mqtt_open(config, printer_index, insecure)
        output = _collect_printer_gcode_output(
            client,
            report["gcode"],
            window=report["window"],
            drain=report["drain"],
        )
    finally:
        if owns_client and client is not None:
            _disconnect_mqtt_client(client)

    return {
        "name": name,
        "label": report["label"],
        "gcode": report["gcode"],
        **output,
    }


def _extract_report_commands(*texts):
    import re

    pattern = re.compile(
        r"(M(?:92|145|201|203|204|205|206|218|290|301|420|425|665|851|907)\b[^\r\n+]*)"
    )

    commands = {}
    for text in texts:
        if not text:
            continue
        for match in pattern.findall(text):
            command = match.strip()
            prefix = command.split()[0]
            commands.setdefault(prefix, command)
    return commands


def _build_command_group(commands, keys):
    return [
        {"command": key, "value": commands[key]}
        for key in keys
        if key in commands
    ]


def _read_printer_settings_summary(printer_index=None):
    printer_index = _service_printer_index(printer_index)
    with borrow_mqtt(printer_index) as mqtt:
        live_z_offset = mqtt.get_z_offset_state()
        if not live_z_offset.get("available"):
            try:
                live_z_offset = mqtt.refresh_z_offset(timeout=Z_OFFSET_REFRESH_TIMEOUT_S)
            except TimeoutError:
                live_z_offset = mqtt.get_z_offset_state()

    import cli.mqtt as cli_mqtt

    # One shared connection for all three reports instead of paying the full
    # connect/login handshake per report. If the shared open fails, fall back
    # to per-report connections so error handling matches previous behavior.
    shared_client = None
    config = app.config.get("config")
    if config:
        try:
            shared_client = cli_mqtt.mqtt_open(
                config, printer_index, app.config.get("insecure", False)
            )
        except Exception:
            shared_client = None

    reports = {}
    try:
        for name in ("settings", "probe_offset", "babystep"):
            try:
                reports[name] = _read_printer_report(
                    name, printer_index=printer_index, client=shared_client
                )
            except Exception as exc:
                reports[name] = {"name": name, "error": str(exc)}
    finally:
        if shared_client is not None:
            _disconnect_mqtt_client(shared_client)

    commands = _extract_report_commands(
        reports.get("settings", {}).get("cleaned_output", ""),
        reports.get("probe_offset", {}).get("cleaned_output", ""),
        reports.get("babystep", {}).get("cleaned_output", ""),
    )

    highlights = []
    if live_z_offset.get("available"):
        highlights.append({
            "label": "Live Z-Offset",
            "command": "MQTT 1021",
            "value": f"{live_z_offset['mm']:.2f} mm",
        })
    if "M851" in commands:
        highlights.append({
            "label": "Stored Probe Offset",
            "command": "M851",
            "value": commands["M851"],
        })
    if "M420" in commands:
        highlights.append({
            "label": "Bed Leveling",
            "command": "M420",
            "value": commands["M420"],
        })
    if "M301" in commands:
        highlights.append({
            "label": "Hotend PID",
            "command": "M301",
            "value": commands["M301"],
        })

    groups = {
        name: _build_command_group(commands, keys)
        for name, keys in _SUMMARY_COMMAND_GROUPS.items()
    }

    return {
        "status": "ok",
        "live_z_offset": _serialize_z_offset_state(live_z_offset),
        "highlights": highlights,
        "groups": groups,
        "reports": {
            key: {
                "name": value.get("name", key),
                "label": value.get("label"),
                "gcode": value.get("gcode"),
                "available": "error" not in value,
                "error": value.get("error"),
            }
            for key, value in reports.items()
        },
    }


@app.get("/api/printer/bed-leveling")
def app_api_printer_bed_leveling():
    """Read the bilinear bed leveling grid from the printer.

    Opens a short-lived MQTT connection, sends M420 V, parses the BL-Grid
    response and returns the grid with statistics. Takes up to ~15 seconds.
    Do not call this during an active print.
    """
    printer_index = _requested_printer_index()
    # get_mqtt_service (not borrow_mqtt): read-only check that must not start
    # a stopped service or fail when no service is registered yet.
    mqtt_svc = get_mqtt_service(printer_index)
    if mqtt_svc is not None and getattr(mqtt_svc, "is_printing", False):
        return {"error": "Cannot read bed leveling data while printing"}, 409
    data, err = _read_bed_leveling_grid(printer_index=printer_index)
    if err is not None:
        return err
    return data


@app.get("/api/printer/settings-summary")
def app_api_printer_settings_summary():
    printer_index = _requested_printer_index()
    mqtt_svc = get_mqtt_service(printer_index)
    if mqtt_svc is not None and getattr(mqtt_svc, "is_printing", False):
        return {"error": "Cannot read printer settings while printing"}, 409
    try:
        return _read_printer_settings_summary(printer_index=printer_index)
    except TimeoutError as exc:
        return {"error": str(exc)}, 504
    except ConnectionError as exc:
        return {"error": str(exc)}, 503


def _octoprint_status():
    """(state, online) of the requested printer without waiting for its MQTT service."""
    mqtt = get_mqtt_service(_requested_printer_index())
    if mqtt is None or not web.octoprint.is_online(mqtt.last_message_time):
        return {}, False
    return mqtt.get_state(), True


@app.get("/api/printer")
def app_api_octoprint_printer():
    state, online = _octoprint_status()
    if not online:
        return {"error": "Printer is not operational"}, 409
    return web.octoprint.printer_payload(state, online)


@app.get("/api/job")
def app_api_octoprint_job():
    return web.octoprint.job_payload(*_octoprint_status())


@app.get("/api/printer/runtime-state")
def app_api_printer_runtime_state():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        state = _build_runtime_state_payload(mqtt, printer_index=printer_index)
    return {"status": "ok", **state}


@app.get("/api/printer/alerts")
def app_api_printer_alerts():
    buffer = _get_printer_alert_buffer()
    limit = request.args.get("limit", 20, type=int)
    after = request.args.get("after", None, type=int)
    return buffer.snapshot(limit=limit, after_id=after)


@app.get("/api/printer/bed-leveling/last")
def app_api_printer_bed_leveling_last():
    """Return the most recently saved bed leveling grid for the requested printer."""
    import glob
    import re
    if not _log_dir:
        return {"error": "No log directory configured (set ANKERCTL_LOG_DIR)"}, 404
    printer_index = _requested_printer_index()
    bed_dir = os.path.join(_log_dir, "bed_leveling")
    files = sorted(glob.glob(os.path.join(bed_dir, f"*_p{printer_index}.bed")))
    if not files:
        # Legacy files predate per-printer tracking (no _pN suffix); keep them
        # visible as a fallback so pre-fix installs don't lose saved data.
        suffixed = re.compile(r"_p\d+\.bed$")
        files = sorted(
            f for f in glob.glob(os.path.join(bed_dir, "*.bed"))
            if not suffixed.search(f)
        )
    if not files:
        return {"error": "No saved bed leveling data found"}, 404
    with open(files[-1]) as f:
        data = json.load(f)
    data["saved_at"] = re.sub(r"(?:_p\d+)?\.bed$", "", os.path.basename(files[-1]))
    return data


def _local_web_host_port():
    host = os.getenv("FLASK_HOST") or "127.0.0.1"
    if host in {"0.0.0.0", "::"}:
        host = "127.0.0.1"
    port = os.getenv("FLASK_PORT") or str(app.config.get("port") or "4470")
    return host, port


def _validate_selected_printer_camera(camera_settings, *, stream_state=True):
    if camera_settings.get("effective_source") != web.camera.CAMERA_SOURCE_PRINTER:
        return None

    printer_index = camera_settings.get("printer_index", app.config.get("printer_index", 0))
    if not _printer_video_supported(printer_index=printer_index):
        return {"error": "Printer camera is not supported for the selected printer"}, 400

    if not stream_state:
        return None

    vq = get_video_service(printer_index)
    if not vq:
        return {"error": "Video service not available"}, 503
    if not getattr(vq, "video_enabled", False):
        return {"error": "Enable printer video before taking a snapshot"}, 409
    if not _video_has_recent_frame(vq):
        return {
            "error": "Printer video is enabled, but no live camera frames are available yet. Wait for live video to appear and try again."
        }, 409
    return None


def _capture_selected_camera_snapshot_temp(camera_settings, *, scale=None, for_timelapse=False, require_active_stream=True):
    camera_error = _validate_selected_printer_camera(camera_settings, stream_state=False)
    if camera_error is not None:
        raise ValueError(camera_error)

    ffmpeg_path = _ffmpeg_path()
    if not ffmpeg_path:
        raise RuntimeError("ffmpeg not installed")

    if require_active_stream:
        camera_error = _validate_selected_printer_camera(camera_settings, stream_state=True)
        if camera_error is not None:
            raise ValueError(camera_error)

    temp_path = web.camera.create_temp_snapshot_file()
    host, port = _local_web_host_port()
    extra_headers = _internal_video_header()
    web.camera.capture_camera_snapshot_to_file(
        camera_settings,
        ffmpeg_path,
        temp_path,
        host=host,
        port=port,
        timeout=SNAPSHOT_FFMPEG_TIMEOUT_SEC,
        for_timelapse=for_timelapse,
        scale=scale,
        extra_headers=extra_headers,
    )
    return temp_path


@app.get("/api/camera/frame")
def app_api_camera_frame():
    """Return a current frame from the selected camera as an inline JPEG."""
    from flask import after_this_request, send_file

    camera_settings = _resolve_camera_settings(printer_index=_requested_printer_index())
    if not camera_settings.get("effective_source"):
        return {"error": camera_settings.get("detail") or "No camera source is available"}, 400

    try:
        temp_path = _capture_selected_camera_snapshot_temp(camera_settings, scale=(1280, 720))
    except ValueError as exc:
        payload, status = exc.args[0]
        return payload, status
    except web.camera.CameraCaptureError as exc:
        return {"error": str(exc)}, 502
    except subprocess.TimeoutExpired:
        return {"error": "Camera frame timed out waiting for a response."}, 504
    except RuntimeError as exc:
        return _internal_error(exc)
    except OSError as exc:
        return _internal_error(exc, "Camera frame capture failed")

    @after_this_request
    def _cleanup(response):
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return response

    return send_file(temp_path, mimetype="image/jpeg", as_attachment=False)


def _prewarm_video_service(printer_index, timeout=8.0):
    """Start the VideoQueue and wait for frames before ffmpeg connects.

    Calls viewer_connected() so _video_requested() returns True immediately,
    which causes worker_run() to activate the live stream rather than idling.
    Returns the VideoQueue instance so the caller can release the viewer session
    via viewer_disconnected() after the capture is complete.
    """
    vq = get_video_service(printer_index)
    if not vq:
        return None
    vq.viewer_connected()
    if vq.state == RunState.Stopped:
        try:
            vq.start()
            vq.await_ready()
        except Exception:
            vq.viewer_disconnected()
            return None
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if _video_has_recent_frame(vq):
            break
        time.sleep(0.15)
    return vq


@app.get("/api/camera/stream")
def app_api_camera_stream():
    """Return a persistent MJPEG preview stream for both printer and external cameras."""
    printer_index = _requested_printer_index()
    camera_settings = _resolve_camera_settings(printer_index=printer_index)
    effective_source = camera_settings.get("effective_source")

    fps_raw = request.args.get("fps", None)
    quality_raw = request.args.get("quality", "5")
    source_param = request.args.get("source", "auto")
    try:
        fps = max(1, min(30, int(fps_raw))) if fps_raw is not None else None
        quality = max(1, min(31, int(quality_raw)))
    except (TypeError, ValueError):
        fps = None
        quality = 5

    if source_param == web.camera.CAMERA_SOURCE_PRINTER:
        effective_source = web.camera.CAMERA_SOURCE_PRINTER
    elif source_param == web.camera.CAMERA_SOURCE_EXTERNAL:
        effective_source = web.camera.CAMERA_SOURCE_EXTERNAL

    if effective_source == web.camera.CAMERA_SOURCE_PRINTER:
        ffmpeg_path = _ffmpeg_path()
        if not ffmpeg_path:
            return {"error": "ffmpeg not installed"}, 500

        flask_host, flask_port = _local_web_host_port()

        # The prewarm blocks until frames flow (~4s cold start). Werkzeug buffers
        # headers together with the first body chunk, so HA/Frigate would time
        # out waiting for headers. Yielding a 2-byte MJPEG preamble first flushes
        # headers immediately; MJPEG clients ignore pre-boundary preamble data.
        def generate():
            yield b"\r\n"  # flush response headers before blocking on prewarm
            prewarm_vq = _prewarm_video_service(printer_index)
            video_url = (
                f"http://{flask_host}:{flask_port}/video"
                f"?for_timelapse=1&printer_index={printer_index}"
            )
            extra_headers = _internal_video_header()
            try:
                proc = web.camera.open_printer_mjpeg_stream(
                    ffmpeg_path,
                    video_url,
                    fps=fps or 5,
                    scale=(1280, 720),
                    quality=quality,
                    extra_headers=extra_headers,
                )
                try:
                    for frame in web.camera.iter_mjpeg_frames(proc):
                        yield (
                            b"--frame\r\n"
                            b"Content-Type: image/jpeg\r\n"
                            b"Cache-Control: no-store\r\n"
                            b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                            + frame + b"\r\n"
                        )
                finally:
                    web.camera.stop_external_mjpeg_stream(proc)
            except web.camera.CameraCaptureError:
                pass
            finally:
                if prewarm_vq is not None:
                    prewarm_vq.viewer_disconnected()

    elif effective_source == web.camera.CAMERA_SOURCE_EXTERNAL:
        stream_url = web.camera.external_stream_url(camera_settings)
        if not stream_url:
            return {"error": "External camera has no stream URL configured."}, 400
        ffmpeg_path = _ffmpeg_path()
        if not ffmpeg_path:
            return {"error": "ffmpeg not installed"}, 500
        try:
            proc = web.camera.open_external_mjpeg_stream(
                ffmpeg_path,
                stream_url,
                scale=(1280, 720),
            )
        except ValueError as exc:  # a stored URL that the URL checks now refuse
            return {"error": str(exc)}, 400
        except web.camera.CameraCaptureError as exc:
            return {"error": str(exc)}, 502

        stop_once = threading.Lock()

        def stop_stream():
            # ffmpeg is already running here. If the body is never iterated
            # (HEAD, early disconnect) generate()'s finally never runs, so the
            # response's close hook reaps it too; whichever runs first wins.
            if stop_once.acquire(blocking=False):
                web.camera.stop_external_mjpeg_stream(proc)

        def generate():
            try:
                for frame in web.camera.iter_mjpeg_frames(proc):
                    yield (
                        b"--frame\r\n"
                        b"Content-Type: image/jpeg\r\n"
                        b"Cache-Control: no-store\r\n"
                        b"Content-Length: " + str(len(frame)).encode("ascii") + b"\r\n\r\n"
                        + frame + b"\r\n"
                    )
            finally:
                stop_stream()

    else:
        return {"error": "No camera source is currently active."}, 400

    response = Response(generate(), mimetype="multipart/x-mixed-replace; boundary=frame")
    response.headers["Cache-Control"] = "no-store"
    if effective_source == web.camera.CAMERA_SOURCE_EXTERNAL:
        response.call_on_close(stop_stream)
    return response


def _truthy_query_flag(value):
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


@app.get("/api/snapshot")
def app_api_snapshot():
    """Capture a JPEG snapshot from the camera and return it.

    With ``?save=1`` the snapshot is also archived into the Snapshots gallery.
    """
    import subprocess
    from datetime import datetime
    from flask import after_this_request, send_file

    printer_index = _requested_printer_index()
    camera_settings = _resolve_camera_settings(printer_index=printer_index)
    if not camera_settings.get("effective_source"):
        return {"error": camera_settings.get("detail") or "No camera source is available"}, 400

    prewarm_vq = None
    if camera_settings.get("effective_source") == web.camera.CAMERA_SOURCE_PRINTER:
        prewarm_vq = _prewarm_video_service(printer_index)

    try:
        temp_path = _capture_selected_camera_snapshot_temp(
            camera_settings, for_timelapse=True, require_active_stream=False
        )
    except ValueError as exc:
        payload, status = exc.args[0]
        return payload, status
    except web.camera.CameraCaptureError as exc:
        return _internal_error(exc, "Snapshot failed")
    except subprocess.TimeoutExpired:
        return {"error": "Snapshot timed out waiting for a camera frame. Wait for the camera to respond and try again."}, 504
    except RuntimeError as exc:
        return _internal_error(exc)
    except OSError as err:
        return _internal_error(err, "Snapshot could not run ffmpeg")
    finally:
        if prewarm_vq is not None:
            prewarm_vq.viewer_disconnected()

    # Register the temp-file cleanup before anything else can fail.
    @after_this_request
    def _cleanup(response):
        try:
            os.remove(temp_path)
        except OSError:
            pass
        return response

    # Archiving into the Snapshots gallery is opt-in (?save=1, the UI button).
    # Home Assistant polls this URL as a camera still image; a plain GET must
    # not write to disk or count against snapshot retention.
    if not _truthy_query_flag(request.args.get("save")):
        return send_file(temp_path, mimetype="image/jpeg", as_attachment=False)

    taken_at = datetime.now().astimezone()
    with borrow_mqtt(printer_index) as mqtt:
        timelapse = getattr(mqtt, "timelapse", None) if mqtt else None
        if timelapse:
            try:
                timelapse.save_manual_snapshot(
                    temp_path,
                    camera_settings=camera_settings,
                    taken_at=taken_at,
                )
            except OSError as err:
                log.warning(f"Manual snapshot archive save failed: {err}")

    return send_file(temp_path, mimetype="image/jpeg", as_attachment=False)

@app.get("/api/history")
def app_api_history():
    """Return print history as JSON with pagination.

    Query params:
      filter: "active" (default) | "all" | <integer printer index>
    """
    printer_index = _requested_printer_index()
    limit = request.args.get("limit", 50, type=int)
    offset = request.args.get("offset", 0, type=int)
    limit = max(1, min(limit, 500))
    offset = max(0, offset)

    filter_arg = (request.args.get("filter") or "active").lower()
    if filter_arg == "all":
        history_filter = None
        selected_history_printer_index = None
    elif filter_arg == "active":
        history_filter = printer_index
        selected_history_printer_index = printer_index
    else:
        try:
            selected_history_printer_index = int(filter_arg)
        except (TypeError, ValueError):
            selected_history_printer_index = printer_index
        history_filter = selected_history_printer_index

    # Build a name lookup from config so each entry carries a printer_name.
    printer_names = {}
    config = app.config.get("config")
    if config:
        try:
            with config.open() as cfg:
                if cfg:
                    for i, p in enumerate(cfg.printers):
                        printer_names[i] = p.name
        except Exception:
            pass

    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"entries": [], "total": 0}
        entries = mqtt.history.get_history(
            limit=limit, offset=offset, printer_index=history_filter
        )
        total = mqtt.history.get_count(printer_index=history_filter)
    serialized_entries = []
    for entry in entries:
        item = dict(entry)
        thumbnail_printer_index = item.get("printer_index")
        if thumbnail_printer_index is None:
            thumbnail_printer_index = selected_history_printer_index if history_filter is not None else printer_index
        item["thumbnail_url"] = (
            url_for(
                "app_api_history_thumbnail",
                entry_id=item["id"],
                printer_index=thumbnail_printer_index,
            )
            if item.get("thumbnail_available")
            else None
        )
        pi = item.get("printer_index")
        if pi is not None:
            item["printer_name"] = printer_names.get(pi, f"Printer {pi}")
        else:
            item["printer_name"] = None
        serialized_entries.append(item)
    return {"entries": serialized_entries, "total": total}


@app.delete("/api/history")
def app_api_history_clear():
    """Clear print history within the current history filter scope."""
    requested_printer_index = _requested_printer_index()
    filter_arg = (request.args.get("filter") or "active").lower()
    if filter_arg == "all":
        clear_printer_index = None
    elif filter_arg == "active":
        clear_printer_index = requested_printer_index
    else:
        try:
            clear_printer_index = int(filter_arg)
        except (TypeError, ValueError):
            clear_printer_index = requested_printer_index
    with borrow_mqtt(requested_printer_index) as mqtt:
        if mqtt.history.has_active_entry(printer_index=clear_printer_index):
            return {"error": "Cannot clear history while a print is in progress"}, 409
        mqtt.history.clear(printer_index=clear_printer_index)
    return {"status": "ok"}


@app.post("/api/history/delete")
def app_api_history_delete_selected():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}
    raw_ids = payload.get("ids")
    if not isinstance(raw_ids, list):
        return {"error": "ids must be a list of history entry ids"}, 400

    entry_ids = []
    for raw_id in raw_ids:
        try:
            entry_id = int(raw_id)
        except (TypeError, ValueError):
            return {"error": "ids must contain integers"}, 400
        if entry_id > 0 and entry_id not in entry_ids:
            entry_ids.append(entry_id)

    if not entry_ids:
        return {"error": "No history entries were selected"}, 400

    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        entries = [mqtt.history.get_entry(entry_id) for entry_id in entry_ids]
        active = [entry for entry in entries if entry and entry.get("status") == "started"]
        if active:
            return {"error": "Cannot delete an in-progress history entry"}, 409
        deleted = mqtt.history.delete_entries(entry_ids)

    return {
        "status": "ok",
        "deleted": deleted,
        "requested": len(entry_ids),
    }


@app.get("/api/history/<int:entry_id>/thumbnail")
def app_api_history_thumbnail(entry_id):
    from flask import send_file

    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        entry = mqtt.history.get_entry(entry_id)
        if not entry:
            return {"error": "History entry not found"}, 404
        thumbnail_path = mqtt.history.get_thumbnail_path(entry_id)
        preview_url = entry.get("preview_url")

    if thumbnail_path:
        response = send_file(
            thumbnail_path,
            mimetype="image/png",
            as_attachment=False,
            download_name=os.path.basename(thumbnail_path),
        )
        response.headers["Cache-Control"] = "private, max-age=600"
        return response

    if preview_url:
        return _proxy_preview_image_response(preview_url)

    return {"error": "Thumbnail not available for this history entry"}, 404


@app.post("/api/history/<int:entry_id>/reprint")
def app_api_history_reprint(entry_id):
    user_name = request.headers.get("User-Agent", "ankerctl").split(url_for('app_root'))[0]
    printer_index = _requested_printer_index()

    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        if mqtt.is_printing or mqtt.has_pending_print_start or mqtt.is_preparing_print:
            return {"error": "Printer is already busy with another print job"}, 409
        entry = mqtt.history.get_entry(entry_id)
        if not entry:
            return {"error": "History entry not found"}, 404
        archive_path = mqtt.history.get_archive_path(entry_id)
        if not archive_path:
            return {"error": "No archived GCode is available for this history entry"}, 404

    with app.config["config"].open() as cfg:
        rate_limit_mbps, rate_limit_source = cli.util.resolve_upload_rate_mbps_with_source(cfg)

    try:
        with open(archive_path, "rb") as fh:
            archive_bytes = fh.read()
    except FileNotFoundError:
        return {"error": "Archived GCode is no longer available"}, 404

    with app.svc.borrow("filetransfer") as ft:
        if not ft:
            return {"error": "File transfer service unavailable"}, 503
        try:
            ft.send_bytes(
                archive_bytes,
                entry["filename"],
                user_name,
                rate_limit_mbps=rate_limit_mbps,
                start_print=True,
                printer_index=printer_index,
                archive_info={
                    "archive_relpath": entry.get("archive_relpath"),
                    "archive_size": entry.get("archive_size"),
                },
            )
        except ConnectionError as exc:
            log.error(f"History reprint connection error: {exc}")
            return {"error": str(exc)}, 503

    return {
        "status": "ok",
        "name": entry["filename"],
        "upload_rate_mbps": rate_limit_mbps,
        "upload_rate_source": rate_limit_source,
    }


@app.get("/api/filaments")
def app_api_filaments_list():
    """List all filament profiles."""
    return {"filaments": app.filaments.list_all()}


@app.post("/api/filaments")
def app_api_filaments_create():
    """Create a new filament profile."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"error": "Invalid JSON payload"}, 400
    try:
        profile = app.filaments.create(data)
    except ValueError as exc:
        return {"error": str(exc)}, 400
    return profile, 201


@app.put("/api/filaments/<int:profile_id>")
def app_api_filaments_update(profile_id):
    """Update an existing filament profile."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return {"error": "Invalid JSON payload"}, 400
    try:
        profile = app.filaments.update(profile_id, data)
    except ValueError as exc:
        return {"error": str(exc)}, 400
    if profile is None:
        return {"error": "Profile not found"}, 404
    return profile


@app.delete("/api/filaments/<int:profile_id>")
def app_api_filaments_delete(profile_id):
    """Delete a filament profile."""
    deleted = app.filaments.delete(profile_id)
    if not deleted:
        return {"error": "Profile not found"}, 404
    return {"status": "ok"}


@app.post("/api/filaments/<int:profile_id>/apply")
def app_api_filaments_apply(profile_id):
    """Send M104/M140 GCode to the printer for the given filament profile."""
    printer_index = _requested_printer_index()
    profile = app.filaments.get(profile_id)
    if profile is None:
        return {"error": "Profile not found"}, 404
    nozzle = profile.get("nozzle_temp_first_layer") or profile.get("nozzle_temp_other_layer") or profile.get("nozzle_temp", 0)
    bed    = profile.get("bed_temp_first_layer") or profile.get("bed_temp_other_layer") or profile.get("bed_temp", 0)
    try:
        nozzle = max(0, min(int(nozzle), _hotend_nozzle_max_c(printer_index=printer_index)))
        bed    = max(0, min(int(bed), cli.model.HOTEND_BED_MAX_C))
    except (TypeError, ValueError):
        return {"error": "Invalid temperature values in filament profile"}, 422
    gcode = f"M104 S{nozzle}\nM140 S{bed}"
    try:
        with borrow_mqtt(printer_index) as mqtt:
            _assert_filament_service_ready(mqtt)
            mqtt.send_gcode(gcode)
    except RuntimeError as exc:
        return {"error": str(exc)}, 409
    except ConnectionError as exc:
        return {"error": str(exc)}, 503
    return {"status": "ok", "gcode": gcode}


@app.post("/api/filaments/<int:profile_id>/duplicate")
def app_api_filaments_duplicate(profile_id):
    """Duplicate a filament profile."""
    profile = app.filaments.duplicate(profile_id)
    if profile is None:
        return {"error": "Profile not found"}, 404
    return profile, 201


@app.get("/api/filaments/service/swap")
def app_api_filament_service_swap_state():
    printer_index = _requested_printer_index()
    return _serialize_filament_swap_state(_filament_swap_state_get(printer_index=printer_index))


@app.post("/api/filaments/service/preheat")
def app_api_filament_service_preheat():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}
    try:
        profile = _filament_service_profile(payload, "profile_id")
        temp_c = _filament_service_temp(profile, printer_index=printer_index)
        gcode = f"M104 S{temp_c}"
        with borrow_mqtt(printer_index) as mqtt:
            _assert_filament_service_ready(mqtt)
            mqtt.send_gcode(gcode)
    except ValueError as exc:
        return {"error": str(exc)}, 400
    except LookupError as exc:
        return {"error": str(exc)}, 404
    except RuntimeError as exc:
        return {"error": str(exc)}, 409
    except ConnectionError as exc:
        return {"error": str(exc)}, 503

    return {
        "status": "ok",
        "action": "preheat",
        "profile_id": profile["id"],
        "profile_name": profile["name"],
        "target_temp_c": temp_c,
        "gcode": gcode,
    }


@app.post("/api/filaments/service/move")
def app_api_filament_service_move():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}
    action = str(payload.get("action", "")).strip().lower()
    if action not in {"extrude", "retract"}:
        return {"error": "action must be 'extrude' or 'retract'"}, 400

    try:
        config = app.config["config"]
        with config.open() as cfg:
            filament_settings = _normalize_filament_service_settings(
                _resolve_filament_service_settings(cfg) if cfg else cli.model.default_filament_service_config(),
                printer_index=printer_index,
                cfg=cfg,
            )
        profile = _filament_service_profile(payload, "profile_id")
        temp_c = _filament_service_temp(profile, printer_index=printer_index)
        raw_length_mm = payload.get("length_mm", filament_settings["quick_move_length_mm"])
        length_mm = _filament_service_length({"length_mm": raw_length_mm}, "length_mm")
        delta_mm = length_mm if action == "extrude" else -length_mm
        feedrate_mm_min = (
            FILAMENT_SERVICE_EXTRUDE_FEEDRATE_MM_MIN
            if action == "extrude"
            else FILAMENT_SERVICE_RETRACT_FEEDRATE_MM_MIN
        )
        gcode = _build_filament_move_gcode(
            delta_mm,
            feedrate_mm_min=feedrate_mm_min,
        )
        with borrow_mqtt(printer_index) as mqtt:
            _assert_filament_service_ready(mqtt)
            current_temp = mqtt.nozzle_temp
            wait_for_heat = current_temp is None or current_temp < (temp_c - FILAMENT_SERVICE_HEAT_TOLERANCE_C)
            if wait_for_heat:
                mqtt.send_gcode(f"M104 S{temp_c}")
                current_temp = _wait_for_filament_service_nozzle(mqtt, temp_c)
            mqtt.send_gcode(gcode)
    except ValueError as exc:
        return {"error": str(exc)}, 400
    except LookupError as exc:
        return {"error": str(exc)}, 404
    except RuntimeError as exc:
        return {"error": str(exc)}, 409
    except TimeoutError as exc:
        return {"error": str(exc)}, 504
    except ConnectionError as exc:
        return {"error": str(exc)}, 503

    return {
        "status": "ok",
        "action": action,
        "profile_id": profile["id"],
        "profile_name": profile["name"],
        "target_temp_c": temp_c,
        "current_temp_c": current_temp,
        "length_mm": length_mm,
        "gcode": gcode,
    }


@app.post("/api/filaments/service/swap/start")
def app_api_filament_service_swap_start():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}

    config = app.config["config"]
    with config.open() as cfg:
        if not cfg:
            return {"error": "No printers configured"}, 400
        filament_settings = _normalize_filament_service_settings(
            _resolve_filament_service_settings(cfg), printer_index=printer_index, cfg=cfg
        )

    allow_legacy_swap = _filament_service_bool(filament_settings.get("allow_legacy_swap"))
    if "allow_legacy_swap" in payload:
        allow_legacy_swap = _filament_service_bool(payload.get("allow_legacy_swap"))
    manual_swap_preheat_temp_c = _filament_service_manual_swap_temp(filament_settings, printer_index=printer_index)
    if "manual_swap_preheat_temp_c" in payload:
        manual_swap_preheat_temp_c = _filament_service_manual_swap_temp(payload, printer_index=printer_index)

    unload_profile = None
    load_profile = None
    unload_temp_c = manual_swap_preheat_temp_c
    load_temp_c = manual_swap_preheat_temp_c
    prime_length_mm = FILAMENT_SERVICE_SWAP_PRIME_DEFAULT_LENGTH_MM
    unload_length_mm = 0.0
    load_length_mm = 0.0
    unload_feedrate_mm_min = FILAMENT_SERVICE_FEEDRATE_MM_MIN
    load_feedrate_mm_min = FILAMENT_SERVICE_FEEDRATE_MM_MIN
    prime_feedrate_mm_min = FILAMENT_SERVICE_SWAP_PRIME_FEEDRATE_MM_MIN
    home_pause_s = filament_settings.get("swap_home_pause_s", FILAMENT_SERVICE_SWAP_HOME_SETTLE_S)
    z_lift_mm = _filament_swap_advanced_number(
        "swap_z_lift_mm",
        FILAMENT_SERVICE_SWAP_Z_LIFT_MM,
        minimum=0.0,
        maximum=FILAMENT_SERVICE_MAX_LENGTH_MM,
    )
    z_feedrate_mm_min = _filament_swap_advanced_number(
        "swap_z_feedrate_mm_min",
        FILAMENT_SERVICE_SWAP_Z_FEEDRATE_MM_MIN,
        minimum=1.0,
        integer=True,
    )
    cooldown_delay_s = _filament_swap_advanced_number(
        "swap_cooldown_delay_s",
        FILAMENT_SERVICE_SWAP_COOLDOWN_DELAY_S,
        minimum=0.0,
        maximum=FILAMENT_SERVICE_SWAP_MAX_WAIT_S,
    )

    if allow_legacy_swap:
        try:
            unload_profile = _filament_service_profile(payload, "unload_profile_id")
            load_profile = _filament_service_profile(payload, "load_profile_id")
            unload_temp_c = _filament_service_temp(unload_profile, printer_index=printer_index)
            load_temp_c = _filament_service_temp(load_profile, printer_index=printer_index)
            prime_length_mm = _filament_service_length(
                {"prime_length_mm": payload.get("prime_length_mm", filament_settings["swap_prime_length_mm"])},
                "prime_length_mm",
            )
            unload_length_mm = _filament_service_length(
                {"unload_length_mm": payload.get("unload_length_mm", filament_settings["swap_unload_length_mm"])},
                "unload_length_mm",
            )
            load_length_mm = _filament_service_length(
                {"load_length_mm": payload.get("load_length_mm", filament_settings["swap_load_length_mm"])},
                "load_length_mm",
            )
            home_pause_s = _filament_service_seconds(
                {"home_pause_s": payload.get("home_pause_s", home_pause_s)},
                "home_pause_s",
                default=home_pause_s,
            )
        except ValueError as exc:
            return {"error": str(exc)}, 400
        except LookupError as exc:
            return {"error": str(exc)}, 404

        unload_feedrate_mm_min = _filament_swap_advanced_number(
            "swap_unload_feedrate_mm_min",
            FILAMENT_SERVICE_SWAP_UNLOAD_FEEDRATE_MM_MIN,
            minimum=1.0,
            integer=True,
        )
        load_feedrate_mm_min = _filament_swap_advanced_number(
            "swap_load_feedrate_mm_min",
            FILAMENT_SERVICE_SWAP_LOAD_FEEDRATE_MM_MIN,
            minimum=1.0,
            integer=True,
        )
        prime_feedrate_mm_min = _filament_swap_advanced_number(
            "swap_prime_feedrate_mm_min",
            FILAMENT_SERVICE_SWAP_PRIME_FEEDRATE_MM_MIN,
            minimum=1.0,
            integer=True,
        )

    swap_state = {
        "token": token(12),
        "created_at": int(time.time()),
        "printer_index": printer_index,
        "mode": "legacy" if allow_legacy_swap else "manual",
        "phase": "homing" if allow_legacy_swap else "await_manual_swap",
        "message": None,
        "error": None,
        "unload_profile_id": unload_profile["id"] if unload_profile else None,
        "unload_profile_name": unload_profile["name"] if unload_profile else None,
        "load_profile_id": load_profile["id"] if load_profile else None,
        "load_profile_name": load_profile["name"] if load_profile else None,
        "unload_temp_c": unload_temp_c,
        "load_temp_c": load_temp_c,
        "prime_length_mm": prime_length_mm,
        "unload_length_mm": unload_length_mm,
        "load_length_mm": load_length_mm,
        "z_lift_mm": z_lift_mm,
        "z_feedrate_mm_min": z_feedrate_mm_min,
        "park_x_mm": FILAMENT_SERVICE_SWAP_PARK_X_MM,
        "park_y_mm": FILAMENT_SERVICE_SWAP_PARK_Y_MM,
        "home_pause_s": home_pause_s,
        "manual_swap_preheat_temp_c": manual_swap_preheat_temp_c,
        "prime_feedrate_mm_min": prime_feedrate_mm_min,
        "unload_feedrate_mm_min": unload_feedrate_mm_min,
        "load_feedrate_mm_min": load_feedrate_mm_min,
        "cooldown_delay_s": cooldown_delay_s,
    }

    if allow_legacy_swap:
        swap_state["message"] = (
            f"Guided automatic swap will preheat to {manual_swap_preheat_temp_c}°C, "
            f"set {unload_profile['name']} to {unload_temp_c}°C, then home, "
            f"wait {home_pause_s:g}s, raise Z, "
            f"extrude {prime_length_mm} mm, and retract {unload_length_mm} mm."
        )
    else:
        swap_state["message"] = (
            f"Recommended method enabled: preheating nozzle to {manual_swap_preheat_temp_c}°C. "
            "Release the extruder lever, remove the filament manually, insert the new filament, "
            "then confirm. Use Quick Extrude afterward if you need to purge."
        )

    if _filament_swap_state_set_if_absent(swap_state) is None:
        return {"error": "A filament swap is already in progress"}, 409

    try:
        with borrow_mqtt(printer_index) as mqtt:
            _assert_filament_service_ready(mqtt)
            if allow_legacy_swap:
                _filament_swap_start_background(_run_legacy_swap_unload, swap_state["token"], printer_index)
            else:
                mqtt.send_gcode(f"M104 S{manual_swap_preheat_temp_c}")
    except RuntimeError as exc:
        _filament_swap_state_clear(swap_state["token"], printer_index=printer_index)
        return {"error": str(exc)}, 409
    except TimeoutError as exc:
        _filament_swap_state_clear(swap_state["token"], printer_index=printer_index)
        return {"error": str(exc)}, 504
    except ConnectionError as exc:
        _filament_swap_state_clear(swap_state["token"], printer_index=printer_index)
        return {"error": str(exc)}, 503

    return {
        "status": "ok",
        "message": swap_state["message"],
        "gcode": f"M104 S{manual_swap_preheat_temp_c}" if not allow_legacy_swap else None,
        **_serialize_filament_swap_state(swap_state),
    }


@app.post("/api/filaments/service/swap/confirm")
def app_api_filament_service_swap_confirm():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}
    swap_state = _filament_swap_state_get(printer_index=printer_index)
    if swap_state is None:
        return {"error": "No filament swap is in progress"}, 409
    provided_token = payload.get("token")
    if provided_token and provided_token != swap_state["token"]:
        return {"error": "Swap token mismatch"}, 409
    if swap_state.get("phase") in _FILAMENT_SWAP_RUNNING_PHASES:
        return {"error": "Swap stage is still running; wait for it to finish first"}, 409
    printer_index = _service_printer_index(swap_state.get("printer_index", printer_index))

    if swap_state.get("mode") == "manual":
        completed_swap = _filament_swap_state_clear(swap_state["token"], printer_index=printer_index)
        return {
            "status": "ok",
            "message": (
                "Manual swap marked complete. If needed, use Quick Extrude to prime "
                "the new filament."
            ),
            "completed_swap": completed_swap,
            "pending": False,
            "swap": None,
        }

    claimed = _filament_swap_claim_stage(
        swap_state["token"],
        printer_index=printer_index,
        phase="heating_load",
        message=(
            f"Heating for automatic load / purge of {swap_state['load_profile_name']} "
            f"at {swap_state['load_temp_c']}°C."
        ),
        error=None,
    )
    if claimed is None:
        return {"error": "Swap stage is still running; wait for it to finish first"}, 409
    try:
        with borrow_mqtt(printer_index) as mqtt:
            _assert_filament_service_ready(mqtt)
    except RuntimeError as exc:
        _filament_swap_state_update(
            swap_state["token"],
            printer_index=printer_index,
            phase="error",
            message=str(exc),
            error=str(exc),
        )
        return {"error": str(exc)}, 409
    except ConnectionError as exc:
        _filament_swap_state_update(
            swap_state["token"],
            printer_index=printer_index,
            phase="error",
            message=str(exc),
            error=str(exc),
        )
        return {"error": str(exc)}, 503

    _filament_swap_start_background(_run_legacy_swap_load, swap_state["token"], printer_index)
    current_state = _filament_swap_state_get(swap_state["token"], printer_index=printer_index)
    if current_state is None:
        return {
            "status": "ok",
            "message": "Filament changed. Nozzle heater turned off.",
            "pending": False,
            "swap": None,
        }
    return {
        "status": "ok",
        "message": current_state["message"],
        **_serialize_filament_swap_state(current_state),
    }


@app.post("/api/filaments/service/swap/cancel")
def app_api_filament_service_swap_cancel():
    printer_index = _requested_printer_index()
    payload = request.get_json(silent=True) or {}
    swap_state = _filament_swap_state_get(printer_index=printer_index)
    if swap_state is None:
        return {"status": "ok", "pending": False, "swap": None}
    provided_token = payload.get("token")
    if provided_token and provided_token != swap_state["token"]:
        return {"error": "Swap token mismatch"}, 409
    printer_index = _service_printer_index(swap_state.get("printer_index", printer_index))
    cancelled_swap = _filament_swap_state_clear(swap_state["token"], printer_index=printer_index)
    # Wait for the background worker to notice the cancellation so its final
    # GCode sends cannot interleave with a swap started right after this call.
    with app.filament_swap_lock:
        swap_thread = app.filament_swap_threads.get(printer_index)
    if swap_thread is not None:
        if swap_thread.is_alive():
            swap_thread.join(timeout=FILAMENT_SWAP_CANCEL_JOIN_TIMEOUT_S)
        if not swap_thread.is_alive():
            with app.filament_swap_lock:
                if app.filament_swap_threads.get(printer_index) is swap_thread:
                    app.filament_swap_threads.pop(printer_index, None)
    try:
        with borrow_mqtt(printer_index) as mqtt:
            if mqtt:
                mqtt.send_gcode("M104 S0")
    except Exception as exc:
        log.warning("Filament swap cancel: could not send nozzle cooldown: %s", exc)

    return {
        "status": "ok",
        "message": "Filament swap cancelled.",
        "cancelled_swap": cancelled_swap,
        "gcode": "M104 S0",
        "pending": False,
        "swap": None,
    }


@app.get("/api/timelapses")
def app_api_timelapses():
    """List available timelapse videos."""
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt or not mqtt.timelapse:
            return {"error": "Service unavailable"}, 503
        videos = mqtt.timelapse.list_videos()
        enabled = mqtt.timelapse.enabled
    return {"videos": videos, "enabled": enabled}


@app.get("/api/timelapse-snapshots")
def app_api_timelapse_snapshots():
    """List available timelapse snapshot collections and frames."""
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt or not mqtt.timelapse:
            return {"error": "Service unavailable"}, 503
        collections = mqtt.timelapse.list_snapshots()
        enabled = mqtt.timelapse.enabled
    return {"collections": collections, "enabled": enabled}


@app.post("/api/timelapse/current/start")
def app_api_timelapse_current_start():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        try:
            filename = mqtt.start_timelapse_for_current_print()
        except RuntimeError as exc:
            return {"error": str(exc)}, 409
        state = _build_runtime_state_payload(mqtt, printer_index=printer_index)
    return {"status": "ok", "filename": filename, **state}


@app.post("/api/timelapse/current/dismiss")
def app_api_timelapse_current_dismiss():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        mqtt.dismiss_timelapse_start_offer()
        state = _build_runtime_state_payload(mqtt, printer_index=printer_index)
    return {"status": "ok", **state}


@app.post("/api/timelapse/current/pause")
def app_api_timelapse_current_pause():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        try:
            filename = mqtt.pause_timelapse_for_current_print()
        except RuntimeError as exc:
            return {"error": str(exc)}, 409
        state = _build_runtime_state_payload(mqtt, printer_index=printer_index)
    return {"status": "ok", "filename": filename, **state}


@app.post("/api/timelapse/current/resume")
def app_api_timelapse_current_resume():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        try:
            filename = mqtt.resume_timelapse_for_current_print()
        except RuntimeError as exc:
            return {"error": str(exc)}, 409
        state = _build_runtime_state_payload(mqtt, printer_index=printer_index)
    return {"status": "ok", "filename": filename, **state}


@app.post("/api/timelapse/current/stop")
def app_api_timelapse_current_stop():
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt:
            return {"error": "Service unavailable"}, 503
        try:
            filename = mqtt.stop_timelapse_for_current_print()
        except RuntimeError as exc:
            return {"error": str(exc)}, 409
        state = _build_runtime_state_payload(mqtt, printer_index=printer_index)
    return {"status": "ok", "filename": filename, **state}


@app.get("/api/timelapse/<filename>")
def app_api_timelapse_download(filename):
    """Download a timelapse video."""
    from flask import send_file
    if "/" in filename or "\\" in filename or ".." in filename:
        return jsonify({"error": "invalid filename"}), 400
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt or not mqtt.timelapse:
            return {"error": "Service unavailable"}, 503
        path = mqtt.timelapse.get_video_path(filename)
        captures_dir = os.path.realpath(mqtt.timelapse._captures_dir)
    if not path:
        return {"error": "Video not found"}, 404
    if not os.path.realpath(path).startswith(captures_dir + os.sep):
        return jsonify({"error": "invalid filename"}), 400
    return send_file(path, mimetype="video/mp4", as_attachment=False, download_name=filename)


@app.delete("/api/timelapse/<filename>")
def app_api_timelapse_delete(filename):
    """Delete a timelapse video."""
    if "/" in filename or "\\" in filename or ".." in filename:
        return jsonify({"error": "invalid filename"}), 400
    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt or not mqtt.timelapse:
            return {"error": "Service unavailable"}, 503
        captures_dir = os.path.realpath(mqtt.timelapse._captures_dir)
        path = mqtt.timelapse.get_video_path(filename)
        if not path or not os.path.realpath(path).startswith(captures_dir + os.sep):
            return {"error": "Video not found"}, 404
        deleted = mqtt.timelapse.delete_video(filename)
    if not deleted:
        return {"error": "Video not found"}, 404
    return {"status": "ok"}


@app.get("/api/timelapse-snapshot/<collection_id>/<filename>")
def app_api_timelapse_snapshot_download(collection_id, filename):
    """Return a timelapse snapshot JPG for preview or download."""
    from flask import send_file

    if (
        "/" in collection_id or "\\" in collection_id or ".." in collection_id
        or "/" in filename or "\\" in filename or ".." in filename
    ):
        return jsonify({"error": "invalid filename"}), 400

    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt or not mqtt.timelapse:
            return {"error": "Service unavailable"}, 503
        path = mqtt.timelapse.get_snapshot_path(collection_id, filename)
        captures_dir = os.path.realpath(mqtt.timelapse._captures_dir)

    if not path:
        return {"error": "Snapshot not found"}, 404
    if not os.path.realpath(path).startswith(captures_dir + os.sep):
        return jsonify({"error": "invalid filename"}), 400

    download = request.args.get("download")
    return send_file(
        path,
        mimetype="image/jpeg",
        as_attachment=download in {"1", "true", "yes"},
        download_name=filename,
    )


@app.delete("/api/timelapse-snapshot/<collection_id>")
def app_api_timelapse_snapshot_collection_delete(collection_id):
    """Delete a snapshot collection or discard a resumable paused capture."""
    if "/" in collection_id or "\\" in collection_id or ".." in collection_id:
        return jsonify({"error": "invalid filename"}), 400

    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt or not mqtt.timelapse:
            return {"error": "Service unavailable"}, 503
        try:
            deleted = mqtt.timelapse.delete_snapshot_collection(collection_id)
        except RuntimeError as exc:
            return {"error": str(exc)}, 409

    if not deleted:
        return {"error": "Snapshot collection not found"}, 404
    return {"status": "ok"}


@app.delete("/api/timelapse-snapshot/<collection_id>/<filename>")
def app_api_timelapse_snapshot_delete(collection_id, filename):
    """Delete an archived timelapse snapshot JPG."""
    if (
        "/" in collection_id or "\\" in collection_id or ".." in collection_id
        or "/" in filename or "\\" in filename or ".." in filename
    ):
        return jsonify({"error": "invalid filename"}), 400

    printer_index = _requested_printer_index()
    with borrow_mqtt(printer_index) as mqtt:
        if not mqtt or not mqtt.timelapse:
            return {"error": "Service unavailable"}, 503
        try:
            deleted = mqtt.timelapse.delete_snapshot(collection_id, filename)
        except RuntimeError as exc:
            return {"error": str(exc)}, 409

    if not deleted:
        return {"error": "Snapshot not found"}, 404
    return {"status": "ok"}


def register_services(app):
    config = app.config.get("config")
    if not config:
        return

    with config.open() as cfg:
        if not cfg:
            return

        supported_indexes = []
        camera_supported_indexes = []
        for index, printer in enumerate(getattr(cfg, "printers", [])):
            if printer.model in UNSUPPORTED_PRINTERS:
                continue
            supported_indexes.append(index)
            if printer.model not in PRINTERS_WITHOUT_CAMERA:
                camera_supported_indexes.append(index)

    wanted_mqtt_services = {mqtt_service_name(index) for index in supported_indexes}
    wanted_video_services = {video_service_name(index) for index in camera_supported_indexes}
    wanted_pppp_services = {pppp_service_name(index) for index in camera_supported_indexes}
    for name, svc in list(iter_mqtt_services()):
        if name in wanted_mqtt_services:
            continue
        if app.svc.refs.get(name, 0) > 0:
            # Active WebSocket handlers are still holding references. Stopping the service
            # now would close the MQTT connection under them. Skip and retry on next reload.
            log.warning(f"Skipping stop of MQTT service {name!r}: {app.svc.refs[name]} active reference(s); will retry on next reload")
            continue
        svc.stop()
        try:
            svc.await_stopped()
        except Exception as exc:
            log.debug(f"Service {name} stop wait failed: {exc}")
        app.svc.unregister(name)

    for prefix, legacy_name, wanted_names, label in (
        (VIDEO_SERVICE_PREFIX, LEGACY_VIDEO_SERVICE_NAME, wanted_video_services, "video"),
        (PPPP_SERVICE_PREFIX, LEGACY_PPPP_SERVICE_NAME, wanted_pppp_services, "PPPP"),
    ):
        for name, svc in list(getattr(app.svc, "svcs", {}).items()):
            if not (name.startswith(prefix) or name == legacy_name):
                continue
            if name in wanted_names:
                continue
            if app.svc.refs.get(name, 0) > 0:
                log.warning(
                    f"Skipping stop of {label} service {name!r}: "
                    f"{app.svc.refs[name]} active reference(s); will retry on next reload"
                )
                continue
            svc.stop()
            try:
                svc.await_stopped()
            except Exception as exc:
                log.debug(f"Service {name} stop wait failed: {exc}")
            app.svc.unregister(name)

    if not supported_indexes:
        return

    if "filetransfer" not in app.svc:
        app.svc.register("filetransfer", web.service.filetransfer.FileTransferService())

    for printer_index in camera_supported_indexes:
        pppp_name = pppp_service_name(printer_index)
        if pppp_name not in app.svc:
            app.svc.register(pppp_name, web.service.pppp.PPPPService(printer_index=printer_index))

        video_name = video_service_name(printer_index)
        if video_name not in app.svc:
            app.svc.register(video_name, web.service.video.VideoQueue(printer_index=printer_index))

    for printer_index in supported_indexes:
        name = mqtt_service_name(printer_index)
        if name in app.svc:
            continue
        svc = web.service.mqtt.MqttQueue(printer_index=printer_index)
        app.svc.register(name, svc)
        svc.start()


@app.get("/api/console/logs")
def app_api_console_logs():
    buffer = _get_console_log_buffer()
    limit = max(1, min(request.args.get("limit", 200, type=int), 1000))
    after_id = request.args.get("after", default=None, type=int)
    return buffer.snapshot(limit=limit, after_id=after_id)


def webserver(config, printer_index, host, port, insecure=False, **kwargs):
    """
    Starts the Flask webserver

    Args:
        - config: A configuration object containing configuration information
        - host: A string containing host address to start the server
        - port: An integer specifying the port number of server
        - **kwargs: A dictionary containing additional configuration information

    Returns:
        - None
    """
    _get_console_log_buffer()

    # Filament profile store — initialized once at startup
    config_root = config.config_root
    app.filaments = FilamentStore(db_path=str(config_root / "filament.db"))

    # Ensure a stable Flask secret key that survives container restarts.
    # FLASK_SECRET_KEY env var takes precedence (set at import via from_prefixed_env).
    # Without the env var, the import-time key is a random ephemeral token that
    # changes on every restart.  Replace it with a value persisted in the config dir.
    if not os.getenv("FLASK_SECRET_KEY"):
        persisted = _ensure_private_secret_file(config_root / "flask_secret.key")
        app.secret_key = persisted or token(24)

    # Resolve API key: ENV var takes precedence over config file
    api_key = cli.config.resolve_api_key(config)
    app.config["api_key"] = api_key
    # Camera-only credential for clients that can authenticate only through a URL (SEC-08).
    camera_token = os.getenv("ANKERCTL_CAMERA_TOKEN") or _ensure_private_secret_file(
        config_root / "camera_token.key", nbytes=32
    )
    app.config["camera_token"] = camera_token
    cli.redact.set_secrets([api_key, camera_token])
    cli.redact.install()
    if api_key:
        log.info("API key authentication enabled")
    else:
        log.info("No API key set. Authentication disabled.")

    printer_index_locked = os.getenv("PRINTER_INDEX") is not None
    app.config["printer_index_locked"] = printer_index_locked

    with config.open() as cfg:
        # If PRINTER_INDEX env var is not set, use the persisted active_printer_index
        # from the config file (only if it is within valid range).
        if not printer_index_locked and cfg and hasattr(cfg, "active_printer_index"):
            saved = cfg.active_printer_index
            if 0 <= saved < len(cfg.printers):
                printer_index = saved

        if cfg and printer_index >= len(cfg.printers):
            log.critical(f"Printer number {printer_index} out of range, max printer number is {len(cfg.printers)-1} ")
        video_supported = False
        active_model = None
        if cfg and printer_index < len(cfg.printers):
            active_model = cfg.printers[printer_index].model
            video_supported = active_model not in PRINTERS_WITHOUT_CAMERA
        unsupported = active_model in UNSUPPORTED_PRINTERS if active_model else False
        app.config["config"] = config
        app.config["login"] = bool(cfg)
        app.config["printer_index"] = printer_index
        app.config["port"] = port
        app.config["host"] = host
        app.config["insecure"] = insecure
        app.config["video_supported"] = video_supported
        app.config["unsupported_device"] = unsupported
        app.config.update(kwargs)
        has_supported_printer = any(
            printer.model not in UNSUPPORTED_PRINTERS
            for printer in getattr(cfg, "printers", [])
        ) if cfg else False
        if cfg and has_supported_printer:
            register_services(app)
        if cfg and unsupported:
            log.warning(
                f"Active device {active_model} is not supported by ankerctl — "
                "printer-control endpoints stay blocked, but supported printers keep their MQTT observers."
            )

    @app.context_processor
    def inject_debug():
        return {"debug_mode": os.getenv("ANKERCTL_DEV_MODE", "false").lower() == "true"}

    _configure_access_log_noise()
    app.run(host=host, port=port)


if os.getenv("ANKERCTL_DEV_MODE", "false").lower() == "true":
    @app.get("/api/debug/state")
    def app_api_debug_state():
        printer_index = _requested_printer_index()
        with borrow_mqtt(printer_index) as mqtt:
            if not mqtt:
                return {"error": "Service unavailable"}, 503
            return mqtt.get_state()

    @app.post("/api/debug/config")
    def app_api_debug_config():
        payload = request.get_json(silent=True) or {}
        debug_logging = payload.get("debug_logging")
        printer_index = _requested_printer_index()
        with borrow_mqtt(printer_index) as mqtt:
            if not mqtt:
                return {"error": "Service unavailable"}, 503
            if debug_logging is not None:
                mqtt.set_debug_logging(bool(debug_logging))
        return {"status": "ok"}

    @app.post("/api/debug/simulate")
    def app_api_debug_simulate():
        payload = request.get_json(silent=True) or {}
        event_type = payload.get("type")
        event_payload = payload.get("payload") or {}
        printer_index = _requested_printer_index()
        mqtt_svc = get_mqtt_service(printer_index)
        if event_type in ("start", "finish", "fail") and mqtt_svc is not None and getattr(mqtt_svc, "is_printing", False):
            return {"error": "Cannot simulate print lifecycle events while a real print is in progress"}, 409
        with borrow_mqtt(printer_index) as mqtt:
            if not mqtt:
                return {"error": "Service unavailable"}, 503
            mqtt.simulate_event(event_type, event_payload)
        return {"status": "ok"}

    @app.get("/api/debug/logs")
    def app_api_debug_logs_list():
        import glob
        if not _log_dir:
            return {"files": [], "warning": "No log directory configured (set ANKERCTL_LOG_DIR)"}
        files = glob.glob(os.path.join(_log_dir, "*.log"))
        return {"files": sorted([os.path.basename(f) for f in files])}

    @app.get("/api/debug/logs/<filename>")
    def app_api_debug_logs_content(filename):
        import collections
        if not _log_dir:
            return {"error": "No log directory configured (set ANKERCTL_LOG_DIR)"}, 404
        # basic path traversal protection
        if "/" in filename or "\\" in filename or ".." in filename or not filename.endswith(".log"):
            return {"error": "Invalid filename"}, 400

        filepath = os.path.join(_log_dir, filename)
        if not os.path.realpath(filepath).startswith(os.path.realpath(_log_dir) + os.sep):
            return {"error": "Invalid filename"}, 400
        if not os.path.exists(filepath):
            return {"error": "File not found"}, 404

        lines_count = max(1, min(request.args.get("lines", 500, type=int), 10000))

        try:
            with open(filepath, "r", encoding="utf-8", errors="replace") as f:
                # Use collections.deque to keep only last N lines efficiently
                lines = list(collections.deque(f, lines_count))
                content = "".join(lines)
                return {"filename": filename, "content": content}
        except Exception as e:
            return _internal_error(e, "Could not read the log file")

    @app.get("/api/debug/services")
    def app_api_debug_services():
        result = {}
        for name, svc in app.svc.svcs.items():
            result[name] = {
                "state": svc.state.name,
                "wanted": svc.wanted,
                "refs": app.svc.refs.get(name, 0),
                "type": type(svc).__name__,
            }
        return {"services": result}

    @app.post("/api/debug/services/<name>/restart")
    def app_api_debug_service_restart(name):
        if name not in app.svc.svcs:
            return {"error": f"Unknown service: {name}"}, 404
        svc = app.svc.svcs[name]
        threading.Thread(target=svc.restart, daemon=True).start()
        return {"status": "restarting"}

    @app.post("/api/debug/services/<name>/test")
    def app_api_debug_service_test(name):
        """Run a quick connectivity probe for a PPPP service."""
        if name != LEGACY_PPPP_SERVICE_NAME and not name.startswith(PPPP_SERVICE_PREFIX):
            return {"error": f"Test not supported for service '{name}'"}, 400

        import web.service.pppp as pppp_svc
        config = app.config["config"]
        idx = app.config["printer_index"]
        if name.startswith(PPPP_SERVICE_PREFIX):
            try:
                idx = int(name.split(":", 1)[1])
            except (TypeError, ValueError):
                return {"error": f"Invalid PPPP service name '{name}'"}, 400

        if not config:
            return {"error": "No printer configured"}, 503

        ok = pppp_svc.probe_pppp(config, idx)
        return {"result": "ok" if ok else "fail"}

    @app.get("/api/debug/bed-leveling")
    def app_api_debug_bed_leveling():
        """Read the bed leveling grid from the printer (debug endpoint).

        Delegates to _read_bed_leveling_grid() for the actual work.
        """
        printer_index = _requested_printer_index()
        mqtt_svc = get_mqtt_service(printer_index)
        if mqtt_svc is not None and getattr(mqtt_svc, "is_printing", False):
            return {"error": "Cannot read bed leveling data while printing"}, 409
        data, err = _read_bed_leveling_grid(printer_index=printer_index)
        if err is not None:
            return err
        return data

    @app.get("/api/debug/printer-report/<name>")
    def app_api_debug_printer_report(name):
        printer_index = _requested_printer_index()
        mqtt_svc = get_mqtt_service(printer_index)
        if mqtt_svc is not None and getattr(mqtt_svc, "is_printing", False):
            return {"error": "Cannot read printer report while printing"}, 409
        try:
            return _read_printer_report(name, printer_index=printer_index)
        except KeyError:
            return {"error": f"Unknown printer report: {name}"}, 404
        except TimeoutError as exc:
            return {"error": str(exc)}, 504
        except ConnectionError as exc:
            return {"error": str(exc)}, 503


@app.after_request
def add_security_headers(response):
    """Add security-relevant HTTP headers to every response."""
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'SAMEORIGIN'
    response.headers['Referrer-Policy'] = 'strict-origin-when-cross-origin'
    response.headers['Server'] = 'ankerctl'
    # setdefault: responses with a stricter policy of their own (the sandboxed preview proxy) keep it.
    response.headers.setdefault('Content-Security-Policy', (
        "default-src 'self'; "
        "script-src 'self'; "
        "object-src 'none'; "
        "base-uri 'self'; "
        "frame-ancestors 'self'; "
        "form-action 'self'; "
        "style-src 'self' 'unsafe-inline'; "
        "img-src 'self' data: blob:; "
        "connect-src 'self' ws: wss:; "
        "media-src 'self' blob:;"
    ))
    return response


# GET endpoints that modify state or expose sensitive debug information
# and therefore require auth even though they are GET requests.
# With an API key configured, every GET under /api/ requires authentication except these.
# Deny by default: a new route is protected unless it is added here deliberately
# (tests/test_auth_coverage.py enumerates app.url_map to enforce it).  /api/version is the
# OctoPrint-compatible connection test slicers call; /api/health is a liveness probe.
_PUBLIC_API_GET_PATHS = {"/api/health", "/api/version"}

# Kept as documentation and for tests: paths that were explicitly protected before the
# deny-by-default rule.  Everything here is under /api/ and therefore still protected.
_PROTECTED_GET_PATHS = {
    "/api/ankerctl/server/reload",
    "/api/console/logs",
    "/api/debug/state",
    "/api/debug/logs",
    "/api/debug/services",
    "/api/camera/frame",
    "/api/camera/stream",
    "/api/snapshot",
    # Sensitive credential exposure: HA MQTT password, Apprise URLs/keys
    "/api/settings/mqtt",
    "/api/settings/filament-service",
    "/api/settings/filament-service/advanced",
    "/api/settings/timelapse",
    "/api/notifications/settings",
    # Exposes printer serial numbers, IP addresses, and MAC addresses
    "/api/printers",
    # Exposes printer serial number and internal camera stream/snapshot URLs
    "/api/settings/camera",
    "/api/printer/bed-leveling",
    "/api/printer/bed-leveling/last",
    "/api/printer/settings-summary",
    "/api/printer/z-offset",
    # Exposes full print history (filenames, timestamps, durations)
    "/api/filaments",
    "/api/filaments/service/swap",
    "/api/history",
    "/api/timelapses",
    "/api/timelapse-snapshots",
    # Live filename/task/preview_url/progress state, same sensitivity as the
    # already-protected /api/debug/state and /api/history
    "/api/printer/runtime-state",
    # Proxies an outbound HTTP fetch of an externally-influenced preview_url
    # (see _fetch_remote_image) — unauthenticated access makes this an SSRF
    # trigger, not just a data leak
    "/api/files/printer/thumbnail",
}

# POST endpoints needed for initial printer setup (config import / login)
# URL path prefixes that send commands to the printer and must be blocked
# when the active device is not supported (e.g. eufyMake E1 UV printer).
# Any request whose path starts with one of these prefixes is rejected.
# "/api/filaments" covers both "/api/filaments" (list/create) and
# "/api/filaments/<id>/apply" (preheat), so no separate exact-match set is needed.
_PRINTER_CONTROL_PREFIXES = (
    "/api/printer/",
    "/api/files/",
    "/api/filaments",
)


@app.before_request
def _require_printer_for_control():
    """Return 503 on printer-control endpoints when no printer is configured yet."""
    if app.config["login"]:
        return None
    if request.path.startswith("/static/"):
        return None
    if any(request.path.startswith(prefix) for prefix in _PRINTER_CONTROL_PREFIXES):
        return jsonify({"error": "No printer configured. Please set up ankerctl first."}), 503
    return None


@app.before_request
def _block_unsupported_device():
    """Block printer-control endpoints when the active device is unsupported.

    This guard runs before auth so that the 503 is returned even on
    unauthenticated requests — the device must simply never be commanded.
    Static assets and config/setup paths are always allowed so the UI
    remains reachable for configuration changes. Scoped to the requested
    printer_index (not just whichever printer is globally "active"), so a
    blocked device mixed into the same account doesn't shadow requests for
    a different, fully-supported printer.
    """
    path = request.path

    # Always allow static assets
    if path.startswith("/static/"):
        return None

    # Block printer-control paths
    if any(path.startswith(prefix) for prefix in _PRINTER_CONTROL_PREFIXES):
        if _printer_is_unsupported(printer_index=_requested_printer_index()):
            return jsonify({"error": "Active device is not supported by ankerctl"}), 503

    return None


def _safe_same_site_redirect_target(path, params=None):
    """Build a redirect target that is guaranteed to stay on this app."""
    from urllib.parse import urlencode, urlparse

    target = path or "/"
    if params:
        query = urlencode(params, doseq=True)
        if query:
            target = f"{target}?{query}"

    # Browsers accept several malformed slash variants as external URLs.
    normalized = target.replace("\\", "")
    parsed = urlparse(normalized)
    if parsed.scheme or parsed.netloc or normalized.startswith("//"):
        return url_for("app_root")

    if not normalized.startswith("/"):
        normalized = "/" + normalized.lstrip("/")
    return normalized


_SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})

# Wrong API keys per client: more than _KEY_FAILURE_LIMIT in _KEY_FAILURE_WINDOW seconds locks
# that client out for the window, so the key cannot be probed at speed (SEC-10). The client is
# request.remote_addr: the real peer behind Caddy only with ANKERCTL_TRUST_PROXY.
_KEY_FAILURE_LIMIT = 10
_KEY_FAILURE_WINDOW = 60.0
_KEY_FAILURES = {}
_KEY_FAILURES_LOCK = threading.Lock()


_SHARED_PEER_WARNED = []


def _key_failure_client():
    """The client the lockout applies to, or None if clients cannot be told apart.

    Behind a reverse proxy that ankerctl does not trust (ANKERCTL_TRUST_PROXY unset), every
    request comes from the proxy's loopback address, so locking that address would lock out
    every client at once. Keys have a minimum length that makes guessing impractical anyway,
    so in that case nobody is locked out and the operator is told how to fix it.
    """
    addr = request.remote_addr or "?"
    proxied = bool(request.headers.get("X-Forwarded-For"))
    if proxied and addr in ("127.0.0.1", "::1") and not app.config.get("TRUST_PROXY"):
        if not _SHARED_PEER_WARNED:
            _SHARED_PEER_WARNED.append(True)
            log.warning(
                "Requests arrive through a reverse proxy that is not trusted, so the API-key "
                "lockout cannot tell clients apart and is off. Set ANKERCTL_TRUST_PROXY=true "
                "when ankerctl is reachable only through that proxy."
            )
        return None
    return addr


def _key_lockout_response():
    resp = jsonify({"error": "Too many failed API key attempts; try again in a minute."})
    resp.status_code = 429
    resp.headers["Retry-After"] = str(int(_KEY_FAILURE_WINDOW))
    return resp


def _key_failure_times(client, now):
    times = _KEY_FAILURES.get(client, [])
    return [t for t in times if now - t < _KEY_FAILURE_WINDOW]


def _key_attempts_blocked():
    client = _key_failure_client()
    if client is None:
        return False
    now = time.monotonic()
    with _KEY_FAILURES_LOCK:
        recent = _key_failure_times(client, now)
        _KEY_FAILURES[client] = recent
        return len(recent) >= _KEY_FAILURE_LIMIT


def _record_key_failure():
    client = _key_failure_client()
    if client is None:
        return
    now = time.monotonic()
    with _KEY_FAILURES_LOCK:
        recent = _key_failure_times(client, now)
        recent.append(now)
        _KEY_FAILURES[client] = recent
        if len(_KEY_FAILURES) > 4096:  # bound memory under address churn
            _KEY_FAILURES.pop(next(iter(_KEY_FAILURES)))


def _request_from_own_origin():
    """True unless the browser says this request comes from another origin (SEC-02).

    Sibling hosts on the same tailnet are *same-site*, so SameSite cookies do not stop their
    form posts or WebSocket handshakes.  ``Origin`` (sent by browsers on POST and WebSocket
    handshakes) must name this host; without it, ``Sec-Fetch-Site`` must not say same-site or
    cross-site.  Requests with neither header are not from a modern browser and pass.
    """
    from urllib.parse import urlsplit

    origin = request.headers.get("Origin")
    if origin is not None:
        if origin == "null":
            return False
        parts = urlsplit(origin)
        scheme = parts.scheme.lower()
        if scheme not in ("http", "https") or (request.is_secure and scheme != "https"):
            return False
        return parts.netloc.lower() == (request.host or "").lower()
    return request.headers.get("Sec-Fetch-Site") in (None, "", "same-origin", "none")


@app.before_request
def _check_request_host():
    """Without an API key, refuse public host names (DNS rebinding)."""
    if app.config.get("api_key") or web.hosts.is_trusted_host(request.host):
        return None
    log.warning("Refused request for unknown host name %r", request.host)
    return jsonify({
        "error": "Unknown host name. Set an API key or list the name in ANKERCTL_ALLOWED_HOSTS."
    }), 403


@app.before_request
def _check_request_origin():
    """Refuse cross-origin browser writes and WebSocket handshakes; authenticate WS pre-upgrade."""
    is_ws = request.path.startswith("/ws/")
    # GET /api/snapshot?save=1 archives a frame and prunes old ones: a write, so a sibling
    # host's <img> or prefetch must not trigger it with the operator's cookie.
    is_write_get = request.path == "/api/snapshot" and _truthy_query_flag(request.args.get("save"))
    if request.method in _SAFE_METHODS and not is_ws and not is_write_get:
        return None
    if request.headers.get("X-Api-Key") and not is_ws:
        # A web page cannot add a custom header cross-origin without a CORS preflight, which
        # this server never grants, so header clients (slicers, scripts) are not forged forms.
        return None
    if not _request_from_own_origin():
        log.warning("Refused cross-origin %s %s", request.method, request.path)
        return jsonify({"error": "Cross-origin request refused"}), 403
    if is_ws:
        offered_key = request.headers.get("X-Api-Key") or request.args.get("apikey")
        if offered_key and not _session_is_authenticated() and _key_attempts_blocked():
            return _key_lockout_response()
        if not _ws_request_authorized():
            # Before flask_sock completes the 101 upgrade, not after it. Wrong keys count
            # toward the same lockout as HTTP requests.
            if offered_key:
                _record_key_failure()
            return jsonify({"error": "Unauthorized"}), 401
    return None


@app.before_request
def _check_api_key():
    """Middleware: enforce API key on write operations (POST/PUT/DELETE).

    Read-only requests (GET) are allowed without auth so the WebUI
    stays accessible.  The API key is only required for mutations.

    There is no setup-time exemption: if an operator has already configured
    an API key (env var or config file) before first-run setup, that key is
    required for the setup endpoints too. If no key is configured at all,
    the early return above already allows everything, including setup.
    """
    api_key = app.config.get("api_key")
    if not api_key:
        # No key configured → allow all requests (backwards compatible)
        return None

    # Allow static assets without auth
    if request.path.startswith("/static/"):
        return None

    # Check ?apikey= URL parameter. For browser UI navigation we redirect to
    # strip the key from the visible URL and set a session cookie instead.
    # API endpoints and /video are accessed by programmatic clients (HA, ffmpeg,
    # Frigate) that don't persist session cookies across redirects, so skip the
    # redirect entirely and let the request proceed directly.  WebSocket
    # handshakes never follow redirects, so /ws/* must be exempt too.
    url_key = request.args.get("apikey")
    header_key = request.headers.get("X-Api-Key")
    camera_token = request.args.get("camera_token")
    if (url_key or header_key or camera_token) and not _session_is_authenticated() and _key_attempts_blocked():
        return _key_lockout_response()
    if camera_token and not url_key and not header_key:
        if _camera_token_valid(camera_token):
            if _camera_token_allows(request):
                return None  # this request only; no session
            return jsonify({"error": "The camera token only grants camera access."}), 403
        _record_key_failure()
    if url_key and secrets.compare_digest(url_key, api_key):
        if request.path.startswith("/api/") or request.path == "/video" or request.path.startswith("/ws/"):
            # Authorizes this request only: a key in an API URL never mints a year-long
            # browser session (SEC-10).
            return None
        _mark_session_authenticated()
        from flask import redirect
        params = {key: values for key, values in request.args.lists() if key != "apikey"}
        clean_url = _safe_same_site_redirect_target(request.path, params)
        return redirect(clean_url)

    # Check X-Api-Key header (slicer / programmatic access)
    if header_key and secrets.compare_digest(header_key, api_key):
        return None
    if url_key or header_key:
        _record_key_failure()

    # Read-only requests outside /api/ pass here: "/" renders a locked page for an
    # unauthenticated browser (app_root), and /video and /ws/* check auth in their handlers.
    # Under /api/, reads are denied by default (SEC-05); only _PUBLIC_API_GET_PATHS are open.
    if request.method in ("GET", "HEAD", "OPTIONS") and (
        not request.path.startswith("/api/") or request.path in _PUBLIC_API_GET_PATHS
    ):
        return None

    # --- From here on, auth is required ---

    # Check session cookie (browser), bound to the current API key
    if _session_is_authenticated():
        return None

    # Unauthorized
    return jsonify({"error": "Unauthorized. Provide API key via X-Api-Key header or ?apikey= parameter."}), 401


# Authentication runs before every other request hook, so an unauthenticated request gets 401
# and never learns printer state from a 503 (SEC-12). Order: origin check, then the API key.
_hooks = app.before_request_funcs.setdefault(None, [])
for _hook in (_check_api_key, _check_request_origin):
    _hooks.remove(_hook)
    _hooks.insert(0, _hook)
