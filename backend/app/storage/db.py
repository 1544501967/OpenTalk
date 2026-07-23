"""SQLite session-history store (stdlib ``sqlite3`` only — no new deps).

Persists one row per finished session: searchable metadata (topic /
template / timing / counts / config snapshot) plus filesystem paths to the
transcript JSON and the synthesized audio (wav). The wav bytes stay on disk
under ``transcripts/`` — SQLite stores **only the path**, never a BLOB, so
list/detail stay cheap and the DB file stays small (plan decision).

Thread-safety
-------------
FastAPI is async; sqlite3 blocks. Every public function therefore opens a
**short-lived per-call connection** and the API layer wraps each call in
``asyncio.to_thread`` so the event loop is never blocked. ``check_same_thread
=False`` is set on the connection as a defense-in-depth measure (the
connection never actually crosses threads because it is opened and closed
inside the worker).

Schema insurance
----------------
``_connect`` runs ``CREATE TABLE IF NOT EXISTS`` on every connection. The
check is a metadata-only lookup against ``sqlite_master`` and is cheap, and
it removes a whole class of "table missing" bugs (cold start, fresh test DB,
call before ``init_db``). :func:`init_db` is still exposed and called once at
app startup per the plan, but correctness does not depend on call order.

Path resolution
---------------
``OPENTALK_DB_PATH`` overrides the default ``data/opentalk.db``. The path is
resolved relative to the current working directory (``backend/`` in dev and
under pytest). The parent directory is created on first use.
"""

from __future__ import annotations

import logging
import os
import sqlite3
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("opentalk.storage")

_DEFAULT_DB_PATH = "data/opentalk.db"

# Single-statement DDL so we can ``conn.execute`` it (no implicit COMMIT the
# way ``executescript`` issues). ``audio_path`` / ``fallback_count`` are NULL
# until the TTS job fills them in (TTS is a post-hoc user action).
_CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id           TEXT PRIMARY KEY,
    topic                TEXT,
    template             TEXT,
    created_at           TEXT,
    duration_seconds     REAL,
    segment_count        INTEGER,
    interruption_count   INTEGER,
    config_json          TEXT,
    transcript_path      TEXT,
    audio_path           TEXT,
    fallback_count       INTEGER
)
"""

# Column order — shared by INSERT OR REPLACE and by the record-shape docstring
# on :func:`save_session`. Keep in sync.
_COLUMNS: tuple[str, ...] = (
    "session_id",
    "topic",
    "template",
    "created_at",
    "duration_seconds",
    "segment_count",
    "interruption_count",
    "config_json",
    "transcript_path",
    "audio_path",
    "fallback_count",
)


def _db_path() -> Path:
    """Resolve the sqlite path from env (default ``data/opentalk.db``)."""
    return Path(os.environ.get("OPENTALK_DB_PATH", _DEFAULT_DB_PATH))


def _connect() -> sqlite3.Connection:
    """Open a fresh connection, ensure the parent dir + schema exist.

    Called once per public operation; the caller owns the ``close``.
    """
    path = _db_path()
    # mkdir only when there is a real parent component (skip for "" / ".").
    parent = path.parent
    if str(parent) not in ("", "."):
        parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    # Wait up to 3s on a locked DB (another writer) instead of raising
    # SQLITE_BUSY immediately — the history API is low-concurrency so this
    # only matters under pathological test parallelism.
    conn.execute("PRAGMA busy_timeout = 3000")
    conn.execute(_CREATE_TABLE_SQL)  # CREATE TABLE IF NOT EXISTS — metadata-only.
    return conn


def _row_to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {k: row[k] for k in row.keys()}


def init_db() -> None:
    """Create the sqlite file + ``sessions`` table. Idempotent.

    Called once at app startup (main.py). Per-call schema insurance is
    handled in :func:`_connect`, so calling this is a belt-and-suspenders
    guarantee that the default ``data/opentalk.db`` exists before the first
    request rather than a correctness requirement.
    """
    conn = _connect()
    conn.close()


def save_session(record: dict[str, Any]) -> None:
    """Upsert one session row keyed by ``session_id`` (INSERT OR REPLACE).

    ``record`` keys mirror the table columns; missing keys default to NULL.
    Re-saving the same ``session_id`` (e.g. re-export) overwrites the prior
    row — intended, since the transcript on disk was just regenerated.
    """
    cols = _COLUMNS
    placeholders = ", ".join(f":{c}" for c in cols)
    col_list = ", ".join(cols)
    params = {c: record.get(c) for c in cols}
    conn = _connect()
    try:
        conn.execute(
            f"INSERT OR REPLACE INTO sessions ({col_list}) VALUES ({placeholders})",
            params,
        )
        conn.commit()
    finally:
        conn.close()


def _build_where(
    q: Optional[str], template: Optional[str]
) -> tuple[str, dict[str, Any]]:
    """Build a ``WHERE`` clause + bound params for the topic/template filters."""
    clauses: list[str] = []
    params: dict[str, Any] = {}
    if q:
        # LIKE is case-insensitive for ASCII by default; sufficient for the
        # history search box. Substring match on both sides.
        clauses.append("topic LIKE :q")
        params["q"] = f"%{q}%"
    if template:
        clauses.append("template = :template")
        params["template"] = template
    where = (" WHERE " + " AND ".join(clauses)) if clauses else ""
    return where, params


def list_sessions(
    q: Optional[str] = None,
    template: Optional[str] = None,
    limit: int = 50,
    offset: int = 0,
) -> list[dict[str, Any]]:
    """Return matching sessions newest-first (``created_at DESC``).

    ``q`` is a substring match on ``topic``; ``template`` is an exact match.
    ``limit``/``offset`` paginate (limit clamped to [0, 500]).
    """
    where, params = _build_where(q, template)
    # Clamp to sane bounds — guards against ``?limit=99999999`` style abuse.
    limit = max(0, min(int(limit), 500))
    offset = max(0, int(offset))
    params["_limit"] = limit
    params["_offset"] = offset
    conn = _connect()
    try:
        rows = conn.execute(
            f"SELECT * FROM sessions{where} "
            "ORDER BY created_at DESC LIMIT :_limit OFFSET :_offset",
            params,
        ).fetchall()
        return [_row_to_dict(r) for r in rows]
    finally:
        conn.close()


def count_sessions(
    q: Optional[str] = None, template: Optional[str] = None
) -> int:
    """Total row count under the same filters :func:`list_sessions` uses."""
    where, params = _build_where(q, template)
    conn = _connect()
    try:
        row = conn.execute(
            f"SELECT COUNT(*) AS c FROM sessions{where}", params
        ).fetchone()
        return int(row["c"]) if row is not None else 0
    finally:
        conn.close()


def get_session(session_id: str) -> Optional[dict[str, Any]]:
    """Return one session row, or ``None`` if not present."""
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT * FROM sessions WHERE session_id = ?", (session_id,)
        ).fetchone()
        return _row_to_dict(row) if row is not None else None
    finally:
        conn.close()


def update_audio_path(
    session_id: str,
    audio_path: Optional[str],
    fallback_count: Optional[int] = None,
) -> bool:
    """Patch ``audio_path`` (+ optional ``fallback_count``) on a saved row.

    Called from the TTS completion hook (main.py) once the ``.tts.wav`` is
    written, so the sessions API can later stream the audio. Returns
    ``True`` if a row was updated (``False`` = session not yet saved).
    """
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE sessions SET audio_path = ?, fallback_count = ? "
            "WHERE session_id = ?",
            (audio_path, fallback_count, session_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def update_segment_count(session_id: str, segment_count: int) -> bool:
    """Patch ``segment_count`` on a saved row after a transcript edit.

    Mirrors :func:`update_audio_path`'s shape (single-column parameterized
    UPDATE + ``rowcount``). Called by the transcript-edit endpoint once the
    edited transcript is written so the history list/detail stays consistent.
    Returns ``True`` if a row was updated.
    """
    conn = _connect()
    try:
        cur = conn.execute(
            "UPDATE sessions SET segment_count = ? WHERE session_id = ?",
            (segment_count, session_id),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def _unlink_safe(path_str: Optional[str]) -> None:
    """Delete a file, ignoring "missing" (idempotent delete contract)."""
    if not path_str:
        return
    try:
        Path(path_str).unlink()
    except FileNotFoundError:
        pass
    except Exception as exc:  # pragma: no cover - best-effort cleanup
        logger.warning("could not delete file %s: %s", path_str, exc)


def delete_session(session_id: str) -> bool:
    """Delete the DB row + its transcript/audio files.

    Returns ``True`` if a row existed (and was deleted), ``False`` if the
    session was unknown. Missing files are not an error — the delete is
    idempotent. The DB row is removed *before* the files are unlinked so a
    failed unlink never leaves a dangling row (a stray file is preferable
    to a row pointing at a path that may still be the source of truth).
    """
    conn = _connect()
    try:
        row = conn.execute(
            "SELECT transcript_path, audio_path FROM sessions WHERE session_id = ?",
            (session_id,),
        ).fetchone()
        if row is None:
            return False
        conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        conn.commit()
        transcript_path = row["transcript_path"]
        audio_path = row["audio_path"]
    finally:
        conn.close()
    _unlink_safe(transcript_path)
    _unlink_safe(audio_path)
    return True


__all__ = [
    "init_db",
    "save_session",
    "list_sessions",
    "count_sessions",
    "get_session",
    "update_audio_path",
    "update_segment_count",
    "delete_session",
]
