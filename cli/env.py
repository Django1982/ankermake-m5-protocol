"""Guarded numeric parsing of environment variables.

Every integer or float read from the environment goes through ``env_int`` or
``env_float``. An unset variable yields the default silently; an empty,
malformed, non-finite or too-small value yields the default with a warning
(logged once per variable and value) instead of raising, so a typo in
``.env`` cannot crash startup or turn a request into an HTTP 500.
"""

import logging
import math
import os

log = logging.getLogger("cli.env")

# (name, raw value) pairs already reported, so a value re-read on every config
# load does not repeat its warning.
_warned = set()


def _warn_once(name, raw, message, *args):
    key = (name, raw)
    if key in _warned:
        return
    _warned.add(key)
    log.warning(message, *args)


def _env_number(name, default, parse, kind, min_value, env):
    env = os.environ if env is None else env
    raw = env.get(name)
    if raw is None:
        return default

    text = str(raw).strip()
    if not text:
        _warn_once(name, raw, "Ignoring empty value for %s; using default %r", name, default)
        return default

    try:
        value = parse(text)
    except (TypeError, ValueError):
        _warn_once(name, raw, "Ignoring invalid %s value for %s: %r; using default %r", kind, name, raw, default)
        return default

    if isinstance(value, float) and not math.isfinite(value):
        _warn_once(name, raw, "Ignoring invalid %s value for %s: %r; using default %r", kind, name, raw, default)
        return default

    if min_value is not None and value < min_value:
        _warn_once(name, raw, "Ignoring %s=%r because it is smaller than %s", name, raw, min_value)
        return default

    return value


def env_int(name, default, min_value=None, env=None):
    """Return ``int(env[name])``, or ``default`` when unset or unusable."""
    return _env_number(name, default, int, "integer", min_value, env)


def env_float(name, default, min_value=None, env=None):
    """Return ``float(env[name])``, or ``float(default)`` when unset or unusable."""
    if default is not None:
        default = float(default)
    return _env_number(name, default, float, "float", min_value, env)
