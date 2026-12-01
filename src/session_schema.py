"""session_schema.py -- SQLite schema v3, PRAGMAs, and version mismatch checks.
Purely structural, carries zero actor knowledge.
"""
from __future__ import annotations

import logging
import sqlite3
from pathlib import Path
from typing import Callable, Union

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 3

_MIGRATIONS: list[Callable[[sqlite3.Connection], None]] = []

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS meta (
    session_id           TEXT PRIMARY KEY,
    created_at           TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'in_progress',
    config_snapshot_json TEXT NOT NULL,
    fingerprints_json    TEXT,
    completed_at         TEXT,
    output_csv_filename  TEXT
);

CREATE TABLE IF NOT EXISTS leads (
    place_id             TEXT PRIMARY KEY,
    source_json          TEXT NOT NULL,
    created_at           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS lead_stage (
    place_id             TEXT NOT NULL,
    stage_key            TEXT NOT NULL,
    status               TEXT NOT NULL,
    outcome_kind         TEXT,
    fields_json          TEXT NOT NULL,
    completed_at         TEXT NOT NULL,
    PRIMARY KEY (place_id, stage_key)
);
CREATE INDEX IF NOT EXISTS idx_lead_stage_hot ON lead_stage (stage_key, status);

CREATE TABLE IF NOT EXISTS calls (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    stage_key            TEXT NOT NULL,
    scope                TEXT NOT NULL,
    covers_json          TEXT NOT NULL,
    request_json         TEXT,
    run_id               TEXT,
    run_status           TEXT,
    status               TEXT NOT NULL,
    attempt              INTEGER NOT NULL DEFAULT 1,
    raw_response_json    TEXT,
    error_reason         TEXT,
    started_at           TEXT NOT NULL,
    completed_at         TEXT
);
CREATE INDEX IF NOT EXISTS idx_calls_stage_status ON calls (stage_key, status);

CREATE TABLE IF NOT EXISTS execution_log (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at           TEXT NOT NULL,
    ended_at             TEXT,
    log_filename         TEXT NOT NULL,
    mode                 TEXT NOT NULL,
    ended_reason         TEXT
);
"""


class SessionVersionMismatchError(Exception):
    """Raised when an existing session database has an incompatible schema version."""


def get_user_version(conn: sqlite3.Connection) -> int:
    """Read PRAGMA user_version."""
    cur = conn.cursor()
    cur.execute("PRAGMA user_version;")
    row = cur.fetchone()
    return int(row[0]) if row else 0


def set_user_version(conn: sqlite3.Connection, version: int) -> None:
    """Set PRAGMA user_version."""
    conn.execute(f"PRAGMA user_version = {int(version)};")


def apply_pragmas(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA synchronous = NORMAL;")


def init_connection(db_path: Union[str, Path]) -> sqlite3.Connection:
    """Open connection, apply PRAGMAs, and verify or initialize schema v3."""
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    apply_pragmas(conn)

    v = get_user_version(conn)
    if v == 0:
        # Brand-new file: apply Schema v3 DDL
        conn.executescript(SCHEMA_SQL)
        set_user_version(conn, SCHEMA_VERSION)
        conn.commit()
    elif v != SCHEMA_VERSION:
        conn.close()
        raise SessionVersionMismatchError(
            f"Session database {db_path} has schema version {v}, expected {SCHEMA_VERSION}. "
            "Older v2 files are not migrated -- finish or archive them."
        )

    return conn
