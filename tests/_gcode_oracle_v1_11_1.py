"""Reference copies of the cli.util G-code helpers as of v1.11.1 (fork commit c1d02fc).

Used only as a test oracle: the streaming rewrites must return the same results.
Do not import this module from application code.
"""

import base64
import logging
import re

log = logging.getLogger(__name__)

_TIME_PATTERN = re.compile(r";\s*estimated printing time[^=]*=\s*(.*)", re.IGNORECASE)
_TIME_UNITS   = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _parse_time_seconds(time_str):
    total = 0
    for value, unit in re.findall(r"(\d+)\s*([dhms])", time_str, re.IGNORECASE):
        total += int(value) * _TIME_UNITS[unit.lower()]
    return total or None


def patch_gcode_time(data: bytes) -> bytes:
    """Insert ;TIME:<seconds> before the first G28 if not already present.

    Parses the estimated print time from OrcaSlicer / PrusaSlicer comments
    ('; estimated printing time = 4h 44m 44s') and injects the AnkerMake
    compatible ;TIME: marker so the printer can display the remaining time.
    Returns the (possibly patched) bytes unchanged if the marker already
    exists or no parseable time comment is found.
    """
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        return data

    lines = text.splitlines(keepends=True)
    g28_index = None
    seconds = None

    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.upper().startswith(";TIME:"):
            return data  # Already present — nothing to do

        if g28_index is None and stripped.upper().startswith("G28"):
            g28_index = i

        m = _TIME_PATTERN.search(line)
        if m and seconds is None:
            seconds = _parse_time_seconds(m.group(1))

        if g28_index is not None and seconds is not None:
            break

    if g28_index is None or seconds is None:
        return data

    lines.insert(g28_index, f";TIME:{seconds}\n")
    log.debug(f"patch_gcode_time: inserted ;TIME:{seconds} before line {g28_index + 1}")
    return "".join(lines).encode("utf-8")


_THUMBNAIL_BEGIN_PATTERN = re.compile(
    r"^;\s*(?:thumbnail|png)\s+begin\s+(\d+)[x*](\d+)(?:\s+\d+)?",
    re.IGNORECASE,
)
_THUMBNAIL_END_PATTERN = re.compile(r"^;\s*(?:thumbnail|png)\s+end\b", re.IGNORECASE)


def extract_gcode_thumbnail(data: bytes) -> bytes | None:
    """Extract the largest embedded thumbnail image from slicer GCode."""
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        return None

    best_image = None
    best_area = -1
    current_area = None
    current_lines = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        begin_match = _THUMBNAIL_BEGIN_PATTERN.match(line)
        if begin_match:
            current_area = int(begin_match.group(1)) * int(begin_match.group(2))
            current_lines = []
            continue

        if current_area is not None and _THUMBNAIL_END_PATTERN.match(line):
            encoded = "".join(current_lines).strip()
            current_area_value = current_area
            current_area = None
            current_lines = []
            if not encoded:
                continue
            try:
                image_bytes = base64.b64decode(encoded, validate=False)
            except (ValueError, TypeError):
                continue
            if image_bytes and current_area_value > best_area:
                best_image = image_bytes
                best_area = current_area_value
            continue

        if current_area is None:
            continue

        if line.startswith(";"):
            line = line[1:].strip()
        if line:
            current_lines.append(line)

    return best_image


_LAYER_COUNT_PATTERNS = [
    re.compile(r"^;LAYER_COUNT:(\d+)", re.IGNORECASE),
    re.compile(r"^;\s*total layer(?:s)?\s*(?:number|count)?\s*[=:]\s*(\d+)", re.IGNORECASE),
]


def extract_layer_count(data: bytes) -> int | None:
    """Extract the total layer count from GCode.

    First tries header comments (OrcaSlicer: ;LAYER_COUNT:N,
    ; total layer number: N). Falls back to counting ;LAYER_CHANGE
    markers for PrusaSlicer which has no header count comment.
    Returns None if neither method yields a result.
    """
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        return None

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue  # Blank lines (e.g. around thumbnail blocks) don't end the header
        if not line.startswith(";"):
            break  # Header ends at first non-comment content line
        for pattern in _LAYER_COUNT_PATTERNS:
            m = pattern.match(line)
            if m:
                return int(m.group(1))

    # Fallback: count ;LAYER_CHANGE markers (PrusaSlicer)
    count = text.count(";LAYER_CHANGE")
    return count if count > 0 else None


_FILAMENT_METADATA_PATTERNS = {
    "type": re.compile(r"^;\s*filament_type\s*=\s*(.+?)\s*$", re.IGNORECASE),
    "vendor": re.compile(r"^;\s*filament_vendor\s*=\s*(.+?)\s*$", re.IGNORECASE),
}


def extract_filament_info(data: bytes) -> dict:
    """Extract slicer filament type and vendor comments from GCode."""
    try:
        text = data.decode("utf-8", errors="replace")
    except Exception:
        return {}

    result = {}
    for line in text.splitlines():
        for key, pattern in _FILAMENT_METADATA_PATTERNS.items():
            match = pattern.match(line.strip())
            if not match:
                continue
            value = match.group(1).strip().strip('"').strip()
            if value:
                result[key] = value
        if len(result) == len(_FILAMENT_METADATA_PATTERNS):
            break
    return result
