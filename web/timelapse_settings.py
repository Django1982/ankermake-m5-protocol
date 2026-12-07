import os

import cli.model


def _printer_from_config(cfg, printer_index):
    printers = getattr(cfg, "printers", None) or []
    if printer_index < 0 or printer_index >= len(printers):
        return None
    return printers[printer_index]


def _normalize_bool(value, default=False):
    if value is None:
        return bool(default)
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1", "yes", "on")
    return bool(value)


def _normalize_int(value, default, minimum=None):
    try:
        result = int(value)
    except (TypeError, ValueError):
        result = int(default)
    if minimum is not None:
        result = max(int(minimum), result)
    return result


def _normalize_light(value):
    if value == "snapshot":
        return "snapshot"
    if value in (True, "session", "on"):
        return "session"
    return None


def _normalize_camera_source(value):
    source = str(value or "follow").strip().lower()
    if source in {"home", "current", "selected", "camera"}:
        return "follow"
    if source in {"printer", "external", "follow"}:
        return source
    return "follow"


def allowed_output_roots(config_root=None):
    """Bases a timelapse output directory may live under (SEC-04).

    ``<config root>/captures`` (the default) and ``TIMELAPSE_CAPTURES_DIR``, which only the
    administrator sets (environment, not the web API).  Returned as resolved real paths.
    """
    from platformdirs import PlatformDirs

    roots = [os.path.join(str(PlatformDirs("ankerctl").user_config_path), "captures")]
    if config_root:
        roots.append(os.path.join(str(config_root), "captures"))
    env_dir = os.getenv("TIMELAPSE_CAPTURES_DIR")
    if env_dir and env_dir.strip():
        roots.append(env_dir.strip())
    resolved = []
    for root in roots:
        real = os.path.realpath(os.path.expanduser(root))
        if real not in resolved:
            resolved.append(real)
    return resolved


def confine_output_dir(path, config_root=None):
    """Return ``path`` resolved, or raise ValueError if it is outside every allowed base.

    Symlinks are followed before the check, so a link inside the base cannot point out of it.
    """
    raw = str(path or "").strip()
    if not raw:
        raise ValueError("Timelapse output directory is empty.")
    real = os.path.realpath(os.path.expanduser(raw))
    for root in allowed_output_roots(config_root):
        try:
            if os.path.commonpath([real, root]) == root:
                return real
        except ValueError:  # different drives on Windows: not inside this root
            continue
    raise ValueError(
        "Timelapse output directory must be inside the captures directory "
        "(<config dir>/captures or TIMELAPSE_CAPTURES_DIR)."
    )


def normalize_timelapse_settings(data):
    defaults = cli.model.default_timelapse_config()
    merged = cli.model.merge_dict_defaults(data, defaults)
    output_dir = str(merged.get("output_dir") or defaults.get("output_dir") or "").strip()
    if not output_dir:
        output_dir = defaults.get("output_dir")
    return {
        "enabled": _normalize_bool(merged.get("enabled"), defaults.get("enabled", False)),
        "interval": _normalize_int(merged.get("interval"), defaults.get("interval", 30), minimum=1),
        "max_videos": _normalize_int(merged.get("max_videos"), defaults.get("max_videos", 10), minimum=0),
        "save_persistent": _normalize_bool(
            merged.get("save_persistent"),
            defaults.get("save_persistent", True),
        ),
        "output_dir": output_dir,
        "light": _normalize_light(merged.get("light")),
        "camera_source": _normalize_camera_source(merged.get("camera_source")),
    }


def resolve_timelapse_settings(cfg, printer_index=0):
    defaults = cli.model.default_timelapse_config()
    root = getattr(cfg, "timelapse", None)
    if not isinstance(root, dict):
        return defaults

    base = normalize_timelapse_settings(root)
    printer = _printer_from_config(cfg, printer_index)
    if not printer:
        return base

    per_printer = root.get("per_printer")
    if not isinstance(per_printer, dict):
        return base

    raw_entry = per_printer.get(getattr(printer, "sn", None), {})
    if not isinstance(raw_entry, dict):
        return base

    return normalize_timelapse_settings({**base, **raw_entry})


def update_timelapse_settings(cfg, printer_index, payload, config_root=None):
    if not isinstance(payload, dict):
        payload = {}

    printer = _printer_from_config(cfg, printer_index)
    if not printer:
        raise ValueError("No active printer is configured.")

    current = resolve_timelapse_settings(cfg, printer_index)
    if "output_dir" in payload:
        payload = {**payload, "output_dir": confine_output_dir(payload.get("output_dir"), config_root)}
    new_config = normalize_timelapse_settings({**current, **payload})

    root = getattr(cfg, "timelapse", None)
    if not isinstance(root, dict):
        root = {}
    else:
        root = dict(root)

    per_printer = root.get("per_printer")
    if not isinstance(per_printer, dict):
        per_printer = {}
    else:
        per_printer = dict(per_printer)

    per_printer[printer.sn] = new_config
    root["per_printer"] = per_printer
    cfg.timelapse = root
    return new_config
