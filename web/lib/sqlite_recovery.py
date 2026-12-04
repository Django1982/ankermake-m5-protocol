"""Shared SQLite start-up recovery for the history and filament stores.

Only genuine corruption justifies replacing a database file, and even then the old file is
kept.  ``sqlite3.OperationalError`` (a subclass of ``sqlite3.DatabaseError``) covers transient
conditions -- "database is locked", a read-only file, a full disk, an I/O error -- where the
data on disk is intact and must not be touched.
"""

import logging
import os
import sqlite3
import time

log = logging.getLogger(__name__)

# Primary result codes that mean the file itself is damaged or is not a database.
_SQLITE_CORRUPT = 11
_SQLITE_NOTADB = 26
_CORRUPTION_MESSAGES = ("database disk image is malformed", "file is not a database")


def is_corruption(exc: BaseException) -> bool:
    """Return True only for errors that mean the database file is damaged."""
    if not isinstance(exc, sqlite3.DatabaseError) or isinstance(exc, sqlite3.OperationalError):
        return False
    code = getattr(exc, "sqlite_errorcode", None)  # Python 3.11+
    if code is not None:
        return (code & 0xFF) in (_SQLITE_CORRUPT, _SQLITE_NOTADB)
    message = str(exc).lower()
    return any(text in message for text in _CORRUPTION_MESSAGES)


def quarantine_database(db_path, label: str) -> str:
    """Move a corrupt database and its ``-wal``/``-shm`` files aside; return the new path.

    The files are renamed to ``<name>.corrupt-<YYYYmmdd-HHMMSS>`` (plus the same suffixes),
    the convention ``default.json`` already uses, so nothing is deleted and the data can be
    inspected or salvaged later.
    """
    db_path = os.fspath(db_path)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    backup = f"{db_path}.corrupt-{stamp}"
    n = 1
    while os.path.exists(backup):
        n += 1
        backup = f"{db_path}.corrupt-{stamp}-{n}"
    for suffix in ("", "-wal", "-shm"):
        try:
            os.replace(db_path + suffix, backup + suffix)
        except FileNotFoundError:
            pass
    log.warning("%s: database at %s is corrupt; moved it to %s and started a new one.", label, db_path, backup)
    return backup
