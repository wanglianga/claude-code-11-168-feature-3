"""SQLite persistence layer.

One stdlib-sqlite connection (WAL) behind a re-entrant lock. The service runs as a
single uvicorn worker, so every state-machine transaction is serialized — this is
what makes "exactly one effective controller" and two-party handover race-free.
"""
import sqlite3
import threading
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "meeting.db"
_lock = threading.RLock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS meetings (
  id TEXT PRIMARY KEY,
  title TEXT NOT NULL,
  invite_code TEXT NOT NULL UNIQUE,
  host_id TEXT NOT NULL,
  current_deck_id TEXT,
  shared_page INTEGER NOT NULL DEFAULT 1,
  share_rev INTEGER NOT NULL DEFAULT 0,
  control_kind TEXT NOT NULL DEFAULT 'HOST',
  control_user_id TEXT,
  handover_from TEXT,
  handover_to TEXT,
  host_connected INTEGER NOT NULL DEFAULT 1,
  control_alert INTEGER NOT NULL DEFAULT 0,
  host_paused_until REAL NOT NULL DEFAULT 0,
  pinned_deck_id TEXT,
  pinned_page INTEGER,
  pinned_x REAL,
  pinned_y REAL,
  ended INTEGER NOT NULL DEFAULT 0,
  ended_at REAL,
  created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS users (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  name TEXT NOT NULL,
  role TEXT NOT NULL,
  status TEXT NOT NULL,
  online INTEGER NOT NULL DEFAULT 0,
  last_seen REAL NOT NULL DEFAULT 0,
  joined_at REAL NOT NULL,
  admitted_at REAL,
  removed_at REAL,
  removed_was TEXT
);
CREATE INDEX IF NOT EXISTS idx_users_meeting ON users(meeting_id);

CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  user_id TEXT NOT NULL,
  meeting_id TEXT NOT NULL,
  created_at REAL NOT NULL,
  revoked INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_sessions_meeting ON sessions(meeting_id);

CREATE TABLE IF NOT EXISTS decks (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  title TEXT NOT NULL,
  status TEXT NOT NULL,
  from_transport INTEGER NOT NULL DEFAULT 0,
  source TEXT NOT NULL,
  uploading_user TEXT,
  created_at REAL NOT NULL,
  activated_at REAL
);

CREATE TABLE IF NOT EXISTS slides (
  id TEXT PRIMARY KEY,
  deck_id TEXT NOT NULL,
  page INTEGER NOT NULL,
  kind TEXT NOT NULL,
  content BLOB NOT NULL,
  mime TEXT NOT NULL,
  width INTEGER NOT NULL,
  height INTEGER NOT NULL,
  title TEXT,
  text TEXT,
  UNIQUE(deck_id, page)
);
CREATE INDEX IF NOT EXISTS idx_slides_deck ON slides(deck_id, page);

CREATE TABLE IF NOT EXISTS markers (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  deck_id TEXT NOT NULL,
  page INTEGER NOT NULL,
  note TEXT NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_markers_user ON markers(meeting_id, user_id);

CREATE TABLE IF NOT EXISTS handovers (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  from_user_id TEXT NOT NULL,
  to_user_id TEXT NOT NULL,
  status TEXT NOT NULL,
  created_at REAL NOT NULL,
  resolved_at REAL
);

CREATE TABLE IF NOT EXISTS transfers (
  meeting_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  deck_id TEXT NOT NULL,
  mode TEXT NOT NULL,
  loaded_pages TEXT NOT NULL,
  ready INTEGER NOT NULL DEFAULT 0,
  queue TEXT NOT NULL DEFAULT '[]',
  cancelled INTEGER NOT NULL DEFAULT 0,
  paused_until REAL NOT NULL DEFAULT 0,
  updated_at REAL NOT NULL,
  PRIMARY KEY (meeting_id, user_id, deck_id)
);

-- Recording consent is per-person and account-bound. Each row is one decision
-- at the server-effective second; intervals are half-open [effective_at,
-- next_effective_at), so a withdrawal never erases earlier lawful seconds and
-- re-consent never back-fills unrecorded ones.
CREATE TABLE IF NOT EXISTS recording_consents (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  granted INTEGER NOT NULL,
  effective_at REAL NOT NULL,
  created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_consent_user ON recording_consents(meeting_id, user_id, effective_at);

-- Exactly one composite (single-track, MIXED) recorder per meeting. The host
-- only starts/stops the gate; consent itself is never delegated.
CREATE TABLE IF NOT EXISTS recorders (
  meeting_id TEXT PRIMARY KEY,
  mode TEXT NOT NULL DEFAULT 'COMPOSITE_MIXED',
  state TEXT NOT NULL DEFAULT 'IDLE',
  started_at REAL,
  stopped_at REAL,
  run_anchor REAL,
  run_first_second INTEGER NOT NULL DEFAULT 0,
  archived_at REAL,
  archive_path TEXT,
  archive_sha256 TEXT,
  integrity_status TEXT NOT NULL DEFAULT 'NONE',
  integrity_detail TEXT NOT NULL DEFAULT '',
  clip_count INTEGER NOT NULL DEFAULT 0,
  recorded_seconds INTEGER NOT NULL DEFAULT 0
);

-- One row per second actually written to the archive file (the acceptance
-- ledger). source_markers are the per-source unique tokens present in the
-- segment payload; raw_sources is the full per-source payload dump.
CREATE TABLE IF NOT EXISTS recording_clips (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  segment_second INTEGER NOT NULL,
  rel_second INTEGER NOT NULL,
  effective_at REAL NOT NULL,
  source_user_ids TEXT NOT NULL,
  source_markers TEXT NOT NULL,
  source_kinds TEXT NOT NULL,
  payload TEXT NOT NULL,
  raw_sources TEXT NOT NULL,
  UNIQUE(meeting_id, segment_second)
);
CREATE INDEX IF NOT EXISTS idx_clips_meeting ON recording_clips(meeting_id, segment_second);

-- Every second the composite track could not record, with the machine/human
-- reason; replay renders these as explicit gaps and never fills them.
CREATE TABLE IF NOT EXISTS recording_gaps (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  segment_second INTEGER NOT NULL,
  reason_code TEXT NOT NULL,
  reason TEXT NOT NULL,
  blocking_sources TEXT NOT NULL,
  created_at REAL NOT NULL,
  UNIQUE(meeting_id, segment_second)
);

-- Every simulated source second the meeting produced, whether recorded or not.
-- This is what lets tests prove a withheld marker never reached the file,
-- rather than only checking ledger status.
CREATE TABLE IF NOT EXISTS recording_raw_sources (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  segment_second INTEGER NOT NULL,
  user_id TEXT NOT NULL,
  kind TEXT NOT NULL,
  marker TEXT NOT NULL,
  text TEXT NOT NULL,
  recorded INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  UNIQUE(meeting_id, segment_second, user_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_raw_meeting ON recording_raw_sources(meeting_id, segment_second);

-- Member requests to remove their own lawful segments. In composite mode
-- sources cannot be split out, so approval removes whole affected clips/files.
CREATE TABLE IF NOT EXISTS recording_deletion_requests (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  reason TEXT NOT NULL,
  status TEXT NOT NULL,
  decided_by TEXT,
  decision_note TEXT NOT NULL DEFAULT '',
  retention_policy TEXT NOT NULL DEFAULT '',
  created_at REAL NOT NULL,
  decided_at REAL
);

-- Host sharing of a finished archive requires a fresh per-share grant; leaving
-- the meeting never grants future file access and there are no public links.
CREATE TABLE IF NOT EXISTS recording_archive_grants (
  id TEXT PRIMARY KEY,
  meeting_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  granted_by TEXT NOT NULL,
  token TEXT NOT NULL UNIQUE,
  note TEXT NOT NULL DEFAULT '',
  revoked INTEGER NOT NULL DEFAULT 0,
  created_at REAL NOT NULL,
  expires_at REAL
);

-- One exchange of a grant token for a scoped archive session.
CREATE TABLE IF NOT EXISTS recording_archive_sessions (
  id TEXT PRIMARY KEY,
  grant_id TEXT NOT NULL,
  meeting_id TEXT NOT NULL,
  user_id TEXT NOT NULL,
  created_at REAL NOT NULL,
  last_seen REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
  key TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""

# Columns added after the first release; applied idempotently so an existing
# SQLite file opens without a destructive reset.
COLUMN_MIGRATIONS = {
    "users": [("source_marker", "TEXT")],
    "decks": [
        ("record_scope", "TEXT NOT NULL DEFAULT 'MAIN_MEETING'"),
        ("record_note", "TEXT NOT NULL DEFAULT ''"),
        ("scope_user_ids", "TEXT NOT NULL DEFAULT '[]'"),
    ],
    "recorders": [
        ("run_anchor", "REAL"),
        ("run_first_second", "INTEGER NOT NULL DEFAULT 0"),
    ],
}


def _migrate_columns() -> None:
    for table, cols in COLUMN_MIGRATIONS.items():
        existing = {r["name"] for r in _conn.execute(f"PRAGMA table_info({table})")}
        for name, decl in cols:
            if name not in existing:
                _conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")


def connect(path: Path | None = None, reset: bool = False) -> None:
    global _conn, DB_PATH
    if path is not None:
        DB_PATH = Path(path)
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    _conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    _conn.row_factory = sqlite3.Row
    _conn.execute("PRAGMA journal_mode=WAL")
    _conn.executescript(SCHEMA)
    _migrate_columns()
    if reset:
        for table in ("recording_archive_sessions", "recording_archive_grants",
                      "recording_deletion_requests", "recording_raw_sources",
                      "recording_gaps", "recording_clips", "recorders",
                      "recording_consents", "markers", "handovers", "transfers",
                      "slides", "decks", "sessions", "users", "meetings", "meta"):
            _conn.execute(f"DELETE FROM {table}")
        _conn.commit()


def close() -> None:
    global _conn
    with _lock:
        if _conn is not None:
            _conn.close()
            _conn = None


def q(sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    with _lock:
        cur = _conn.execute(sql, params)  # type: ignore[union-attr]
        rows = cur.fetchall()
        cur.close()
        return rows


def q1(sql: str, params: tuple = ()) -> sqlite3.Row | None:
    rows = q(sql, params)
    return rows[0] if rows else None


def ex(sql: str, params: tuple = ()) -> None:
    with _lock:
        _conn.execute(sql, params)  # type: ignore[union-attr]


def exmany(sql: str, seq: list[tuple]) -> None:
    with _lock:
        _conn.executemany(sql, seq)  # type: ignore[union-attr]


def commit() -> None:
    with _lock:
        _conn.commit()  # type: ignore[union-attr]
