"""Filament profile store backed by SQLite."""

import contextlib
import os
import re
import sqlite3
import threading
import logging

from cli.model import HOTEND_ALL_METAL_NOZZLE_MAX_C, HOTEND_BED_MAX_C
from web.lib.sqlite_recovery import is_corruption, quarantine_database

log = logging.getLogger(__name__)

# Fields that are displayed in the UI and must be sanitized against XSS
_TEXT_FIELDS = {"name", "brand", "notes", "material", "color", "seam_position"}

# M-1 equivalent: precompile XSS-strip regex at module load time.
_SANITIZE_RE = re.compile(r'<[^>]{0,1000}>')

# Schema version — bump when adding columns or new indexes.
_CURRENT_SCHEMA_VERSION = 2


def _sanitize_text(value):
    """Strip HTML tags from a string value to prevent stored XSS.

    The tag regex is bounded (it was unbounded once and flagged as polynomial), so tags
    longer than its limit survive it; removing every remaining ``<`` and ``>`` closes that gap.
    The UI escapes on output as well; this is defence in depth.
    """
    if isinstance(value, str):
        return _SANITIZE_RE.sub('', value).replace("<", "").replace(">", "")
    return value


_HEX_COLOR_RE = re.compile(r"^#[0-9A-Fa-f]{6}$")


def _validate_types(safe):
    """Numeric fields must be finite numbers; ``color`` must be ``#rrggbb`` (SEC-01).

    SQLite stores any value in a REAL column, so a string such as ``<img onerror=...>`` used to
    be saved as a "diameter" and later rendered into the page.  Numeric strings are converted.
    """
    import math

    for field, value in list(safe.items()):
        if field in _TEXT_FIELDS or value is None:
            continue
        if isinstance(value, bool):
            safe[field] = int(value)
            continue
        if isinstance(value, str):
            text = value.strip()
            try:
                number = int(text) if re.fullmatch(r"[+-]?\d+", text) else float(text)
            except ValueError:
                raise ValueError(f"{field} must be a number") from None
        elif isinstance(value, (int, float)):
            number = value
        else:
            # ValueError, not TypeError: callers map ValueError to an HTTP 400 for any bad field.
            raise ValueError(f"{field} must be a number")  # noqa: TRY004
        if isinstance(number, float) and not math.isfinite(number):
            raise ValueError(f"{field} must be a finite number")
        safe[field] = number
    color = safe.get("color")
    if color not in (None, "") and not (isinstance(color, str) and _HEX_COLOR_RE.match(color)):
        raise ValueError("color must be a hex colour such as #FFFFFF")


def _normalize_required_name(value):
    """Normalize a required filament profile name and reject blank values."""
    value = _sanitize_text(value)
    if isinstance(value, str):
        value = value.strip()
    if not value:
        raise ValueError("name is required")
    return value


# Profiles are printer-agnostic, so validate against the most permissive
# hardware ceiling (all-metal hotend). The per-printer ceiling is enforced
# at apply/preheat/swap time in the web routes.
_TEMP_BOUNDS = {
    "nozzle_temp_other_layer": (0, HOTEND_ALL_METAL_NOZZLE_MAX_C),
    "nozzle_temp_first_layer": (0, HOTEND_ALL_METAL_NOZZLE_MAX_C),
    "bed_temp_other_layer": (0, HOTEND_BED_MAX_C),
    "bed_temp_first_layer": (0, HOTEND_BED_MAX_C),
}


def _validate_temps(safe):
    """Reject out-of-range temperature fields present in the input dict."""
    for field, (low, high) in _TEMP_BOUNDS.items():
        if field not in safe or safe[field] is None:
            continue
        try:
            value = int(safe[field])
        except (TypeError, ValueError):
            raise ValueError(f"{field} must be a number")
        if value < low or value > high:
            raise ValueError(f"{field} must be between {low} and {high}")


_SCHEMA = """
CREATE TABLE IF NOT EXISTS filaments (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    name                    TEXT NOT NULL,
    brand                   TEXT DEFAULT '',
    material                TEXT DEFAULT 'PLA',
    color                   TEXT DEFAULT '#FFFFFF',
    nozzle_temp_other_layer INTEGER DEFAULT 220,
    nozzle_temp_first_layer INTEGER DEFAULT 225,
    bed_temp_other_layer    INTEGER DEFAULT 60,
    bed_temp_first_layer    INTEGER DEFAULT 65,
    flow_rate               REAL DEFAULT 1.0,
    filament_diameter       REAL DEFAULT 1.75,
    pressure_advance        REAL DEFAULT 0.0,
    max_volumetric_speed    REAL DEFAULT 15.0,
    travel_speed            INTEGER DEFAULT 120,
    perimeter_speed         INTEGER DEFAULT 60,
    infill_speed            INTEGER DEFAULT 80,
    cooling_enabled         INTEGER DEFAULT 1,
    cooling_min_fan_speed   INTEGER DEFAULT 0,
    cooling_max_fan_speed   INTEGER DEFAULT 100,
    seam_position           TEXT DEFAULT 'aligned',
    seam_gap                REAL DEFAULT 0.0,
    scarf_enabled           INTEGER DEFAULT 0,
    scarf_conditional       INTEGER DEFAULT 0,
    scarf_angle_threshold   INTEGER DEFAULT 155,
    scarf_length            REAL DEFAULT 20.0,
    scarf_steps             INTEGER DEFAULT 10,
    scarf_speed             INTEGER DEFAULT 100,
    retract_length          REAL DEFAULT 0.8,
    retract_speed           INTEGER DEFAULT 45,
    retract_lift_z          REAL DEFAULT 0.0,
    wipe_enabled            INTEGER DEFAULT 0,
    wipe_distance           REAL DEFAULT 1.5,
    wipe_speed              INTEGER DEFAULT 40,
    wipe_retract_before     INTEGER DEFAULT 0,
    notes                   TEXT DEFAULT '',
    created_at              TEXT DEFAULT (datetime('now'))
);
"""

# New columns added after initial release — used for ALTER TABLE migration.
_MIGRATION_COLUMNS = [
    ("nozzle_temp_first_layer", "INTEGER DEFAULT 225"),
    ("bed_temp_other_layer",    "INTEGER DEFAULT 60"),
    ("bed_temp_first_layer",    "INTEGER DEFAULT 65"),
    ("flow_rate",               "REAL DEFAULT 1.0"),
    ("cooling_min_fan_speed",   "INTEGER DEFAULT 0"),
    ("cooling_max_fan_speed",   "INTEGER DEFAULT 100"),
    ("seam_position",           "TEXT DEFAULT 'aligned'"),
    ("seam_gap",                "REAL DEFAULT 0.0"),
    ("scarf_enabled",           "INTEGER DEFAULT 0"),
    ("scarf_conditional",       "INTEGER DEFAULT 0"),
    ("scarf_angle_threshold",   "INTEGER DEFAULT 155"),
    ("scarf_length",            "REAL DEFAULT 20.0"),
    ("scarf_steps",             "INTEGER DEFAULT 10"),
    ("scarf_speed",             "INTEGER DEFAULT 100"),
    ("retract_length",          "REAL DEFAULT 0.8"),
    ("retract_speed",           "INTEGER DEFAULT 45"),
    ("retract_lift_z",          "REAL DEFAULT 0.0"),
    ("wipe_enabled",            "INTEGER DEFAULT 0"),
    ("wipe_distance",           "REAL DEFAULT 1.5"),
    ("wipe_speed",              "INTEGER DEFAULT 40"),
    ("wipe_retract_before",     "INTEGER DEFAULT 0"),
]

_DEFAULTS = [
    {
        "name": "Generic PLA",
        "brand": "Generic",
        "material": "PLA",
        "color": "#FFFFFF",
        "nozzle_temp_other_layer": 220,
        "nozzle_temp_first_layer": 225,
        "bed_temp_other_layer": 60,
        "bed_temp_first_layer": 65,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.04,
        "max_volumetric_speed": 15.0,
        "travel_speed": 150,
        "perimeter_speed": 60,
        "infill_speed": 80,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 20,
        "cooling_max_fan_speed": 100,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 0.6,
        "retract_speed": 45,
        "retract_lift_z": 0.0,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "",
    },
    {
        "name": "Generic PETG",
        "brand": "Generic",
        "material": "PETG",
        "color": "#FFFFFF",
        "nozzle_temp_other_layer": 240,
        "nozzle_temp_first_layer": 245,
        "bed_temp_other_layer": 75,
        "bed_temp_first_layer": 80,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.07,
        "max_volumetric_speed": 10.0,
        "travel_speed": 130,
        "perimeter_speed": 50,
        "infill_speed": 70,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 30,
        "cooling_max_fan_speed": 80,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 0.8,
        "retract_speed": 45,
        "retract_lift_z": 0.2,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "",
    },
    {
        "name": "Generic ABS",
        "brand": "Generic",
        "material": "ABS",
        "color": "#FFFFFF",
        "nozzle_temp_other_layer": 245,
        "nozzle_temp_first_layer": 250,
        "bed_temp_other_layer": 90,
        "bed_temp_first_layer": 95,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.05,
        "max_volumetric_speed": 12.0,
        "travel_speed": 150,
        "perimeter_speed": 60,
        "infill_speed": 80,
        "cooling_enabled": 0,
        "cooling_min_fan_speed": 0,
        "cooling_max_fan_speed": 15,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 0.8,
        "retract_speed": 45,
        "retract_lift_z": 0.2,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "",
    },
    {
        "name": "Generic TPU",
        "brand": "Generic",
        "material": "TPU",
        "color": "#FFFFFF",
        "nozzle_temp_other_layer": 230,
        "nozzle_temp_first_layer": 235,
        "bed_temp_other_layer": 40,
        "bed_temp_first_layer": 45,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.1,
        "max_volumetric_speed": 5.0,
        "travel_speed": 100,
        "perimeter_speed": 30,
        "infill_speed": 40,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 30,
        "cooling_max_fan_speed": 60,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 2.0,
        "retract_speed": 25,
        "retract_lift_z": 0.2,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "",
    },
]

# AnkerMake PLA+ profiles from AnkerMake/eufyMake Studio (stock 0.4 mm brass nozzle).
# Seeded into new stores with the generics; added once to existing stores by schema migration v2.
_ANKERMAKE_DEFAULTS = [
    {
        "name": "AnkerMake PLA+ Basic",
        "brand": "AnkerMake",
        "material": "PLA",
        "color": "#FFFFFF",
        "nozzle_temp_other_layer": 200,
        "nozzle_temp_first_layer": 230,
        "bed_temp_other_layer": 65,
        "bed_temp_first_layer": 65,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.0,
        "max_volumetric_speed": 22.0,
        "travel_speed": 150,
        "perimeter_speed": 60,
        "infill_speed": 80,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 100,
        "cooling_max_fan_speed": 100,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 0.8,
        "retract_speed": 60,
        "retract_lift_z": 0.0,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "AnkerMake/eufyMake Studio profile, stock 0.4 mm brass nozzle.",
    },
    {
        "name": "AnkerMake PLA+ Matte",
        "brand": "AnkerMake",
        "material": "PLA",
        "color": "#FFFFFF",
        "nozzle_temp_other_layer": 210,
        "nozzle_temp_first_layer": 230,
        "bed_temp_other_layer": 65,
        "bed_temp_first_layer": 65,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.0,
        "max_volumetric_speed": 22.0,
        "travel_speed": 150,
        "perimeter_speed": 60,
        "infill_speed": 80,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 100,
        "cooling_max_fan_speed": 100,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 0.8,
        "retract_speed": 60,
        "retract_lift_z": 0.0,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "AnkerMake/eufyMake Studio profile, stock 0.4 mm brass nozzle.",
    },
    {
        "name": "AnkerMake PLA+ Metallic",
        "brand": "AnkerMake",
        "material": "PLA",
        "color": "#ACAC8A",
        "nozzle_temp_other_layer": 200,
        "nozzle_temp_first_layer": 220,
        "bed_temp_other_layer": 60,
        "bed_temp_first_layer": 60,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.0,
        "max_volumetric_speed": 20.0,
        "travel_speed": 150,
        "perimeter_speed": 60,
        "infill_speed": 80,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 100,
        "cooling_max_fan_speed": 100,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 1.0,
        "retract_speed": 50,
        "retract_lift_z": 0.0,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "AnkerMake/eufyMake Studio profile, stock 0.4 mm brass nozzle.",
    },
    {
        "name": "AnkerMake PLA+ Silk",
        "brand": "AnkerMake",
        "material": "PLA",
        "color": "#99ADA3",
        "nozzle_temp_other_layer": 210,
        "nozzle_temp_first_layer": 230,
        "bed_temp_other_layer": 65,
        "bed_temp_first_layer": 65,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.0,
        "max_volumetric_speed": 13.0,
        "travel_speed": 150,
        "perimeter_speed": 60,
        "infill_speed": 80,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 100,
        "cooling_max_fan_speed": 100,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 0.5,
        "retract_speed": 20,
        "retract_lift_z": 0.0,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "AnkerMake/eufyMake Studio profile, stock 0.4 mm brass nozzle.",
    },
    {
        "name": "AnkerMake PLA+ Glitter",
        "brand": "AnkerMake",
        "material": "PLA",
        "color": "#00AD66",
        "nozzle_temp_other_layer": 200,
        "nozzle_temp_first_layer": 230,
        "bed_temp_other_layer": 65,
        "bed_temp_first_layer": 65,
        "flow_rate": 1.0,
        "filament_diameter": 1.75,
        "pressure_advance": 0.0,
        "max_volumetric_speed": 22.0,
        "travel_speed": 150,
        "perimeter_speed": 60,
        "infill_speed": 80,
        "cooling_enabled": 1,
        "cooling_min_fan_speed": 100,
        "cooling_max_fan_speed": 100,
        "seam_position": "aligned",
        "seam_gap": 0.0,
        "scarf_enabled": 0,
        "scarf_conditional": 0,
        "scarf_angle_threshold": 155,
        "scarf_length": 20.0,
        "scarf_steps": 10,
        "scarf_speed": 100,
        "retract_length": 0.8,
        "retract_speed": 60,
        "retract_lift_z": 0.0,
        "wipe_enabled": 0,
        "wipe_distance": 1.5,
        "wipe_speed": 40,
        "wipe_retract_before": 0,
        "notes": "AnkerMake/eufyMake Studio profile, stock 0.4 mm brass nozzle.",
    },
]
_DEFAULTS += _ANKERMAKE_DEFAULTS

_FIELDS = [
    "name", "brand", "material", "color",
    "nozzle_temp_other_layer", "nozzle_temp_first_layer",
    "bed_temp_other_layer", "bed_temp_first_layer",
    "flow_rate", "filament_diameter",
    "pressure_advance", "max_volumetric_speed",
    "travel_speed", "perimeter_speed", "infill_speed",
    "cooling_enabled", "cooling_min_fan_speed", "cooling_max_fan_speed",
    "seam_position", "seam_gap",
    "scarf_enabled", "scarf_conditional", "scarf_angle_threshold",
    "scarf_length", "scarf_steps", "scarf_speed",
    "retract_length", "retract_speed", "retract_lift_z",
    "wipe_enabled", "wipe_distance", "wipe_speed", "wipe_retract_before",
    "notes",
]


class FilamentStore:
    """Thread-safe SQLite filament profile store."""

    def __init__(self, db_path):
        self.db_path = db_path
        self._lock = threading.RLock()
        self._conn = None
        self._init_db()

    def _open_connection(self):
        conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            timeout=10,
        )
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.commit()
        return conn

    @contextlib.contextmanager
    def _connect(self):
        """Yield the persistent connection; auto-commits on clean exit, rolls back on exception.

        Holds ``self._lock`` for the whole transaction: the connection is shared across threads
        (``check_same_thread=False``), so two threads inside one implicit transaction corrupt
        it.  Same fix as ``PrintHistory._connect()``; it is an RLock, so callers that already
        hold it are unaffected.
        """
        with self._lock:
            conn = self._conn
            if conn is None:
                raise RuntimeError("Filament store: database connection is closed")
            try:
                yield conn
                conn.commit()
            except BaseException:
                conn.rollback()
                raise

    def close(self):
        """Close the persistent connection. Call from worker_stop / teardown."""
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _recreate_db_after_corruption(self, exc):
        """Replace the database only for genuine corruption, keeping the old files.

        Transient errors (locked, read-only, disk full, I/O) are re-raised untouched: the data
        on disk is intact, and deleting it is the one unrecoverable response.
        """
        db_path = os.fspath(self.db_path)
        if db_path == ":memory:" or not is_corruption(exc):
            raise exc
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        quarantine_database(db_path, "Filament store")

    def _init_db(self):
        with self._lock:
            try:
                self._conn = self._open_connection()
                self._conn.executescript(_SCHEMA)
                self._migrate_schema(self._conn)
                count = self._conn.execute("SELECT COUNT(*) FROM filaments").fetchone()[0]
                if count == 0:
                    self._seed_defaults(self._conn)
                self._conn.commit()
            except sqlite3.DatabaseError as exc:
                self._recreate_db_after_corruption(exc)
                self._conn = self._open_connection()
                self._conn.executescript(_SCHEMA)
                self._migrate_schema(self._conn)
                count = self._conn.execute("SELECT COUNT(*) FROM filaments").fetchone()[0]
                if count == 0:
                    self._seed_defaults(self._conn)
                self._conn.commit()

    def _migrate_schema(self, conn):
        """Apply incremental schema migrations using PRAGMA user_version as the version counter.

        Handles:
        - Rename nozzle_temp -> nozzle_temp_other_layer (SQLite 3.25+)
        - Rename bed_temp -> bed_temp_other_layer (SQLite 3.25+)
        - ADD COLUMN for each new column that may not exist yet
        - v2: insert the AnkerMake profiles into existing stores
        """
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version >= _CURRENT_SCHEMA_VERSION:
                return

            # Version 0 → 1: rename legacy columns and add new ones.
            # Rename legacy columns if they exist (SQLite >= 3.25.0)
            _renames = [
                ("nozzle_temp", "nozzle_temp_other_layer"),
                ("bed_temp",    "bed_temp_other_layer"),
            ]
            for old_col, new_col in _renames:
                try:
                    conn.execute(
                        f"ALTER TABLE filaments RENAME COLUMN {old_col} TO {new_col}"
                    )
                    log.info("Filament store: renamed column %s -> %s", old_col, new_col)
                except sqlite3.OperationalError:
                    # Column doesn't exist (already renamed) or SQLite too old — skip
                    pass
                except Exception as exc:
                    log.warning(
                        "Filament store: could not rename column %s -> %s: %s",
                        old_col,
                        new_col,
                        exc,
                    )

            # Add any missing new columns
            existing = {
                row[1]
                for row in conn.execute("PRAGMA table_info(filaments)").fetchall()
            }
            for col_name, col_def in _MIGRATION_COLUMNS:
                if col_name not in existing:
                    try:
                        conn.execute(
                            f"ALTER TABLE filaments ADD COLUMN {col_name} {col_def}"
                        )
                        log.info("Filament store: added column %s", col_name)
                    except Exception as exc:
                        log.warning("Filament store: could not add column %s: %s", col_name, exc)

            # Version 1 → 2: add the AnkerMake profiles to existing stores. Empty stores are
            # skipped here because _seed_defaults() inserts the full _DEFAULTS right after.
            if version < 2 and conn.execute("SELECT COUNT(*) FROM filaments").fetchone()[0] > 0:
                names = {row[0] for row in conn.execute("SELECT name FROM filaments").fetchall()}
                missing = [p for p in _ANKERMAKE_DEFAULTS if p["name"] not in names]
                for profile in missing:
                    cols = ", ".join(profile.keys())
                    placeholders = ", ".join("?" for _ in profile)
                    conn.execute(
                        f"INSERT INTO filaments ({cols}) VALUES ({placeholders})",
                        list(profile.values()),
                    )
                log.info("Filament store: added %d AnkerMake profiles", len(missing))

            conn.execute(f"PRAGMA user_version = {_CURRENT_SCHEMA_VERSION}")
        except Exception as e:
            log.warning("Filament store: schema migration failed: %s", e)

    def _seed_defaults(self, conn):
        for profile in _DEFAULTS:
            cols = ", ".join(profile.keys())
            placeholders = ", ".join("?" for _ in profile)
            conn.execute(
                f"INSERT INTO filaments ({cols}) VALUES ({placeholders})",
                list(profile.values()),
            )
        log.info("Filament store: seeded %d default profiles", len(_DEFAULTS))

    def list_all(self):
        """Return all filament profiles as list of dicts, ordered by id."""
        with self._lock:
            with self._connect() as conn:
                rows = conn.execute(
                    "SELECT * FROM filaments ORDER BY id ASC"
                ).fetchall()
                return [dict(r) for r in rows]

    def get(self, profile_id):
        """Return a single profile dict or None."""
        with self._lock:
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT * FROM filaments WHERE id = ?", (profile_id,)
                ).fetchone()
                return dict(row) if row else None

    def create(self, data):
        """Insert a new profile. Returns the new profile dict."""
        safe = {k: data[k] for k in _FIELDS if k in data}
        for field in _TEXT_FIELDS:
            if field in safe:
                safe[field] = _sanitize_text(safe[field])
        safe["name"] = _normalize_required_name(safe.get("name"))
        _validate_types(safe)
        _validate_temps(safe)
        cols = ", ".join(safe.keys())
        placeholders = ", ".join("?" for _ in safe)
        with self._lock:
            with self._connect() as conn:
                if sqlite3.sqlite_version_info >= (3, 35, 0):
                    row = conn.execute(
                        f"INSERT INTO filaments ({cols}) VALUES ({placeholders}) RETURNING *",
                        list(safe.values()),
                    ).fetchone()
                    return dict(row)
                cur = conn.execute(
                    f"INSERT INTO filaments ({cols}) VALUES ({placeholders})",
                    list(safe.values()),
                )
                row = conn.execute(
                    "SELECT * FROM filaments WHERE id = ?", (cur.lastrowid,)
                ).fetchone()
                return dict(row)

    def update(self, profile_id, data):
        """Update an existing profile. Returns the updated profile dict or None."""
        safe = {k: data[k] for k in _FIELDS if k in data}
        for field in _TEXT_FIELDS:
            if field in safe:
                safe[field] = _sanitize_text(safe[field])
        if "name" in safe:
            safe["name"] = _normalize_required_name(safe["name"])
        _validate_types(safe)
        _validate_temps(safe)
        if not safe:
            return self.get(profile_id)
        assignments = ", ".join(f"{k} = ?" for k in safe)
        with self._lock:
            with self._connect() as conn:
                if sqlite3.sqlite_version_info >= (3, 35, 0):
                    row = conn.execute(
                        f"UPDATE filaments SET {assignments} WHERE id = ? RETURNING *",
                        list(safe.values()) + [profile_id],
                    ).fetchone()
                    return dict(row) if row else None
                conn.execute(
                    f"UPDATE filaments SET {assignments} WHERE id = ?",
                    list(safe.values()) + [profile_id],
                )
                row = conn.execute(
                    "SELECT * FROM filaments WHERE id = ?", (profile_id,)
                ).fetchone()
                return dict(row) if row else None

    def delete(self, profile_id):
        """Delete a profile. Returns True if deleted, False if not found."""
        with self._lock:
            with self._connect() as conn:
                cur = conn.execute(
                    "DELETE FROM filaments WHERE id = ?", (profile_id,)
                )
                return cur.rowcount > 0

    def duplicate(self, profile_id):
        """Duplicate a profile (copies all fields, appends ' (copy)' to name).

        Returns the new profile dict or None if source not found.
        """
        original = self.get(profile_id)
        if not original:
            return None
        copy = {k: original[k] for k in _FIELDS if k in original}
        copy["name"] = original["name"] + " (copy)"
        return self.create(copy)
