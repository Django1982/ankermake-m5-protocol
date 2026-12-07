"""OctoPrint-compatible /api/printer and /api/job payloads (read only)."""

import time

# The printer answers status queries every few seconds; silence this long means it is gone.
ONLINE_TIMEOUT_SEC = 60.0


def _state_text(state, online):
    if not online:
        return "Offline"
    current = state.get("print", {})
    if current.get("print_state") == "paused":
        return "Paused"
    # Preparing counts as busy so that a dashboard does not dispatch another job.
    if current.get("print_state") in ("preparing", "pre_print", "printing") or current.get("preparing"):
        return "Printing"
    return "Operational"


def is_online(last_message_time):
    return bool(last_message_time) and time.time() - last_message_time < ONLINE_TIMEOUT_SEC


def printer_payload(state, online):
    text = _state_text(state, online)
    temps = state.get("temperature", {})
    idle = text == "Operational"
    return {
        "temperature": {
            tool: {"actual": temps.get(key), "target": temps.get(f"{key}_target"), "offset": 0}
            for tool, key in (("tool0", "nozzle"), ("bed", "bed"))
        },
        "sd": {"ready": False},
        "state": {
            "text": text,
            "flags": {
                "operational": online,
                "printing": text == "Printing",
                "paused": text == "Paused",
                "pausing": False,
                "cancelling": False,
                "sdReady": False,
                "error": False,
                "ready": idle,
                "closedOrError": not online,
            },
        },
    }


def job_payload(state, online):
    text = _state_text(state, online)
    current = state.get("print", {}) if text in ("Printing", "Paused") else {}
    name = current.get("last_filename")
    elapsed, remaining = current.get("elapsed"), current.get("remaining")
    total = elapsed + remaining if elapsed is not None and remaining is not None else None
    return {
        "job": {
            "file": {"name": name, "path": name, "origin": "local", "size": None, "date": None},
            "estimatedPrintTime": total,
            "filament": None,
        },
        "progress": {
            "completion": current.get("last_progress"),
            "filepos": None,
            "printTime": elapsed,
            "printTimeLeft": remaining,
        },
        "state": text,
    }
