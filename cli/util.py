import base64
import re
import sys
import os
import time
import click
import json
import logging as log
from flask import make_response, abort

from cli.model import DEFAULT_UPLOAD_RATE_MBPS, UPLOAD_RATE_MBPS_CHOICES

def require_python_version(major, minor):
    vi = sys.version_info
    if vi.major < major or vi.minor < minor:
        sys.stderr.write(
            "ERROR: Python version too old (%d.%d required but %d.%d installed)\n" % (
                major, minor,
                vi.major, vi.minor
            )
        )
        exit(1)


def json_key_value(str):
    if "=" not in str:
        raise ValueError("Invalid 'key=value' argument")
    key, value = str.split("=", 1)
    try:
        return key, int(value)
    except ValueError:
        try:
            return key, float(value)
        except ValueError:
            return key, value


class EnumType(click.ParamType):
    def __init__(self, enum):
        self.__enum = enum

    def get_missing_message(self, param):
        return "Choose number or name from:\n{choices}".format(
            choices="\n".join(f"{e.value:10}: {e.name}" for e in sorted(self.__enum))
        )

    def convert(self, value, param, ctx):
        try:
            return self.__enum(int(value))
        except ValueError:
            try:
                return self.__enum[value]
            except KeyError:
                self.fail(self.get_missing_message(param), param, ctx)


class FileSizeType(click.ParamType):

    name = "filesize"

    def convert(self, value, param, ctx):
        value = str(value).strip().lower()
        match = re.fullmatch(r"(\d+)([kmgt])?b?", value)
        if not match:
            self.fail(
                "Invalid file size: use a whole number of bytes or a {k,m,g,t}[b] suffix "
                "(examples: 1, 1337kb, 42mb, 17gb)",
                param,
                ctx
            )

        num = int(match.group(1))
        unit = match.group(2)
        if unit == "k":
            return num * 1024**1
        elif unit == "m":
            return num * 1024**2
        elif unit == "g":
            return num * 1024**3
        elif unit == "t":
            return num * 1024**4
        else:
            return num


def parse_json(msg):
    if isinstance(msg, dict):
        return {key: parse_json(value) for key, value in msg.items()}
    elif isinstance(msg, list):
        return [parse_json(value) for value in msg]
    elif isinstance(msg, str):
        try:
            msg = parse_json(json.loads(msg))
        except ValueError:
            pass

    return msg


def pretty_json(msg):
    return json.dumps(parse_json(msg), indent=4)


def pretty_mac(mac):
    parts = []
    while mac:
        parts.append(mac[:2])
        mac = mac[2:]
    return ":".join(parts)


def pretty_size(size):
    for unit in ["", "KB", "MB", "GB", "TB"]:
        if size < 1024.0:
            break
        size /= 1024.0
    return f"{size:3.2f}{unit}"


def iter_chunks(data, chunksize):
    """Yield consecutive ``chunksize`` pieces of ``data`` as ``bytes``.

    Linear: each byte is copied once, one chunk at a time, through a ``memoryview``.  The
    previous ``split_chunks`` re-sliced the whole remaining buffer on every iteration, which
    copied ~40 GiB for a 50 MiB upload and kept a second full copy as a list.
    """
    view = memoryview(data)
    for start in range(0, len(view), chunksize):
        yield bytes(view[start:start + chunksize])


def split_chunks(data, chunksize):
    """Return ``data`` split into ``chunksize`` pieces (a list; prefer ``iter_chunks``)."""
    return list(iter_chunks(data, chunksize))


def parse_http_bool(str):
    if str in {"true", "True", "1"}:
        return True
    elif str in {"false", "False", "0"}:
        return False
    else:
        raise ValueError(f"Could not parse {str!r} as boolean")


def http_abort(code, message):
    response = make_response(f"{message}")
    response.status_code = code
    abort(response)


class RateLimiter:
    def __init__(self, rate_mbps):
        self.rate_mbps = rate_mbps
        self.bytes_per_sec = rate_mbps * 125000
        self.start_time = time.monotonic()
        self.sent_bytes = 0

    def throttle(self, chunk_size):
        self.sent_bytes += chunk_size
        elapsed = time.monotonic() - self.start_time
        expected = self.sent_bytes / self.bytes_per_sec
        if expected > elapsed:
            time.sleep(expected - elapsed)


def _parse_upload_rate_mbps(value):
    if value is None:
        return None
    try:
        rate = int(value)
    except (TypeError, ValueError):
        return None
    if rate in UPLOAD_RATE_MBPS_CHOICES:
        return rate
    return None


def resolve_upload_rate_mbps(config=None, override=None, env_var="UPLOAD_RATE_MBPS"):
    return resolve_upload_rate_mbps_with_source(config=config, override=override, env_var=env_var)[0]


def resolve_upload_rate_mbps_with_source(config=None, override=None, env_var="UPLOAD_RATE_MBPS"):
    if override is not None:
        rate = _parse_upload_rate_mbps(override)
        if rate is None:
            raise ValueError(f"Unsupported upload rate: {override}")
        return rate, "override"

    env_value = os.getenv(env_var)
    env_rate = _parse_upload_rate_mbps(env_value)
    if env_value is not None and env_rate is None:
        log.warning(f"Ignoring unsupported {env_var}={env_value!r}")
    if env_rate is not None:
        return env_rate, "env"
    if config is not None and hasattr(config, "upload_rate_mbps"):
        return config.upload_rate_mbps, "config"
    return DEFAULT_UPLOAD_RATE_MBPS, "default"


def normalize_gcode_lines(gcode: str) -> list[str]:
    """Return executable GCode lines without comments or blank lines."""
    if not isinstance(gcode, str):
        raise TypeError("gcode must be a string")

    lines = []
    for raw_line in gcode.splitlines():
        line = raw_line.split(";", 1)[0].strip()
        if line:
            lines.append(line)
    return lines


_TIME_PATTERN = re.compile(r";\s*estimated printing time[^=]*=\s*(.*)", re.IGNORECASE)
_TIME_UNITS   = {"d": 86400, "h": 3600, "m": 60, "s": 1}


def _parse_time_seconds(time_str):
    total = 0
    for value, unit in re.findall(r"(\d+)\s*([dhms])", time_str, re.IGNORECASE):
        total += int(value) * _TIME_UNITS[unit.lower()]
    return total or None


_GCODE_BLOCK = 256 * 1024  # scan G-code in ~256 KiB blocks that end on a line boundary


def _iter_line_blocks(data, block_size=_GCODE_BLOCK):
    """Yield ``(byte_offset, block)`` slices of ``data`` that each end just after a ``\\n``.

    Because no block splits a line, splitting each block's text gives exactly the lines
    splitting the whole text would, while only one block is ever decoded at a time.
    """
    size = len(data)
    pos = 0
    while pos < size:
        end = data.find(b"\n", min(pos + block_size, size) - 1)
        stop = size if end < 0 else end + 1
        yield pos, bytes(data[pos:stop])
        pos = stop


def _iter_stream_blocks(stream, block_size=_GCODE_BLOCK):
    """Like ``_iter_line_blocks`` for a binary stream: read a block, then finish its line."""
    pos = 0
    while True:
        block = stream.read(block_size)
        if not block:
            return
        if not block.endswith(b"\n"):
            block += stream.readline()
        yield pos, block
        pos += len(block)


def _iter_gcode_lines(data, errors="replace", blocks=None):
    """Yield ``(locator, line)`` for each line of ``data`` without decoding it whole.

    Produces exactly the lines ``data.decode("utf-8", errors).splitlines()`` would (blank
    lines included, no line endings), one block at a time.  ``locator`` is
    ``(block_offset, block_text, char_index)``; ``_line_offset()`` turns it into the line's
    byte offset, exact for ``errors="surrogateescape"``.  ``blocks`` overrides the block
    source (used for streams).
    """
    for block_offset, block in (blocks if blocks is not None else _iter_line_blocks(data)):
        text = block.decode("utf-8", errors)
        char = 0
        for piece in text.splitlines(keepends=True):
            yield (block_offset, text, char), piece.splitlines()[0]
            char += len(piece)


def _line_offset(locator, errors="surrogateescape"):
    block_offset, text, char = locator
    return block_offset + len(text[:char].encode("utf-8", errors))


_M73_START_PATTERN = re.compile(r"M73\s+P0\s+R(\d+)\b")  # stripped, upper-cased line


def _find_time_patch(lines):
    """Return ``(byte_offset, marker)`` for the metadata insertion, or ``None``.

    ``lines`` yields ``(locator, line)`` from ``_iter_gcode_lines(..., "surrogateescape")``.
    Mirrors the original rules: stop as soon as an
    existing ``;TIME:`` line is seen (nothing to do), remember the first ``G28`` line and the
    first slicer time estimate, and stop once both are known.  Without an estimate comment,
    the first ``M73 P0 R<minutes>`` (remaining time at 0 %) supplies the time instead.  The
    header (leading comment and blank lines, as in ``extract_layer_count``) may also give
    ``; total layer number: N``; ``;LAYER_COUNT:N`` is then added unless a ``;LAYER_COUNT:``
    line already appears before the first ``G28``.
    """
    g28_offset = None
    seconds = None
    m73_seconds = None
    in_header = True
    layers = None
    has_layer_count = False
    for locator, line in lines:
        stripped = line.strip().upper()
        if stripped.startswith(";TIME:"):
            return None
        if g28_offset is None:
            if stripped.startswith(";LAYER_COUNT:"):
                has_layer_count = True
            if in_header and stripped and not stripped.startswith(";"):
                in_header = False
            if in_header and layers is None:
                m = _LAYER_COUNT_PATTERNS[1].match(line.strip())
                if m and int(m.group(1)) > 0:
                    layers = int(m.group(1))
            if stripped.startswith("G28"):
                g28_offset = _line_offset(locator)
        if seconds is None:
            m = _TIME_PATTERN.search(line)
            if m:
                seconds = _parse_time_seconds(m.group(1))
        if m73_seconds is None and stripped.startswith("M73"):
            m = _M73_START_PATTERN.match(stripped)
            if m and int(m.group(1)) > 0:
                m73_seconds = int(m.group(1)) * 60
        if g28_offset is not None and seconds is not None:
            break
    if seconds is None:
        seconds = m73_seconds
    if has_layer_count:
        layers = None
    if g28_offset is None or (seconds is None and layers is None):
        return None
    marker = ""
    if seconds is not None:
        marker += f";TIME:{seconds}\n"
    if layers is not None:
        marker += f";LAYER_COUNT:{layers}\n"
    return g28_offset, marker.encode("utf-8")


def patch_gcode_time(data: bytes) -> bytes:
    """Insert ;TIME:<seconds> before the first G28 if not already present.

    Parses the estimated print time from OrcaSlicer / PrusaSlicer comments
    ('; estimated printing time = 4h 44m 44s') and injects the AnkerMake
    compatible ;TIME: marker so the printer can display the remaining time.
    Falls back to ``M73 P0 R<minutes>`` when there is no estimate comment, and
    adds ``;LAYER_COUNT:<n>`` from a header ``; total layer number: <n>`` when
    no ``;LAYER_COUNT:`` line precedes the first G28 (see ``_find_time_patch``).
    Returns ``data`` itself if a ``;TIME:`` marker already exists or there is
    nothing to add.  Every other byte is preserved exactly (the file is no
    longer decoded and re-encoded as a whole, which replaced invalid UTF-8).
    """
    try:
        patch = _find_time_patch(_iter_gcode_lines(data, errors="surrogateescape"))
    except Exception:
        return data
    if patch is None:
        return data
    offset, marker = patch
    view = memoryview(data)
    log.debug(f"patch_gcode_time: inserted {' '.join(marker.decode().split())} at byte {offset}")
    return b"".join((view[:offset], marker, view[offset:]))


def read_upload(stream, block_size=1 << 20):
    """Read a G-code upload from a seekable binary stream, applying ``patch_gcode_time``.

    Two passes over the stream (Werkzeug spools large uploads to a temporary file): the first
    finds the ``;TIME:`` insertion point line by line, the second reads the file straight into
    one buffer of the final size with the marker spliced in.  Peak memory is the result plus
    one block, instead of the raw file plus the patched copy.
    """
    stream.seek(0)

    try:
        patch = _find_time_patch(
            _iter_gcode_lines(None, errors="surrogateescape", blocks=_iter_stream_blocks(stream))
        )
    except Exception:
        patch = None
    size = stream.seek(0, 2)
    stream.seek(0)
    if patch is None:
        offset, marker = size, b""
    else:
        offset, marker = patch
    out = bytearray(size + len(marker))
    view = memoryview(out)
    pos = 0
    # Python 3.10's SpooledTemporaryFile is not an io object and has no readinto(); its read()
    # delegates to the wrapped file, so read into the result through that file instead.
    readinto = getattr(stream, "readinto", None) or getattr(getattr(stream, "_file", None), "readinto", None)
    for limit, shift in ((offset, 0), (size, len(marker))):
        while pos < limit:
            want = min(block_size, limit - pos)
            target = view[pos + shift:pos + shift + want]
            if readinto is not None:
                got = readinto(target)  # straight into the result: no intermediate block
            else:
                block = stream.read(want)
                got = len(block)
                target[:got] = block
            if not got:
                raise EOFError("upload stream ended early")
            pos += got
        if shift == 0 and marker:
            view[offset:offset + len(marker)] = marker
    return out


_THUMBNAIL_BEGIN_PATTERN = re.compile(
    r"^;\s*(?:thumbnail|png)\s+begin\s+(\d+)[x*](\d+)(?:\s+\d+)?",
    re.IGNORECASE,
)
_THUMBNAIL_END_PATTERN = re.compile(r"^;\s*(?:thumbnail|png)\s+end\b", re.IGNORECASE)


def extract_gcode_thumbnail(data: bytes) -> bytes | None:
    """Extract the largest embedded thumbnail image from slicer GCode."""
    best_image = None
    best_area = -1
    current_area = None
    current_lines = []

    try:
        lines = _iter_gcode_lines(data)
        for _, raw_line in lines:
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
    except Exception:
        return None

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
        for _, line in _iter_gcode_lines(data):
            line = line.strip()
            if not line:
                continue  # Blank lines (e.g. around thumbnail blocks) don't end the header
            if not line.startswith(";"):
                break  # Header ends at first non-comment content line
            for pattern in _LAYER_COUNT_PATTERNS:
                m = pattern.match(line)
                if m:
                    return int(m.group(1))

        # Fallback: count ;LAYER_CHANGE markers (PrusaSlicer).  Counting the ASCII marker in
        # the raw bytes matches counting it in the decoded text: UTF-8 never encodes ASCII
        # characters inside multi-byte sequences, and replacement only affects invalid bytes.
        count = data.count(b";LAYER_CHANGE")
    except Exception:
        return None
    return count if count > 0 else None


_FILAMENT_METADATA_PATTERNS = {
    "type": re.compile(r"^;\s*filament_type\s*=\s*(.+?)\s*$", re.IGNORECASE),
    "vendor": re.compile(r"^;\s*filament_vendor\s*=\s*(.+?)\s*$", re.IGNORECASE),
}


def extract_filament_info(data: bytes) -> dict:
    """Extract slicer filament type and vendor comments from GCode."""
    result = {}
    try:
        for _, line in _iter_gcode_lines(data):
            for key, pattern in _FILAMENT_METADATA_PATTERNS.items():
                match = pattern.match(line.strip())
                if not match:
                    continue
                value = match.group(1).strip().strip('"').strip()
                if value:
                    result[key] = value
            if len(result) == len(_FILAMENT_METADATA_PATTERNS):
                break
    except Exception:
        return {}
    return result
