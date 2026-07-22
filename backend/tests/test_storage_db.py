"""Unit tests for the SQLite session-history store (app.storage.db).

Uses a throwaway db path under pytest's ``tmp_path`` so the real
``data/opentalk.db`` is never touched. All public CRUD surface is covered:
init idempotency, upsert, filtered+paginated listing, single-row lookup,
file-deleting delete, and the audio-path patch the TTS hook relies on.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.storage.db import (
    count_sessions,
    delete_session,
    get_session,
    init_db,
    list_sessions,
    save_session,
    update_audio_path,
)


@pytest.fixture(autouse=True)
def isolated_db(tmp_path, monkeypatch):
    """Point the store at a per-test sqlite file so tests are hermetic."""
    db_path = tmp_path / "test.db"
    monkeypatch.setenv("OPENTALK_DB_PATH", str(db_path))
    init_db()
    yield db_path
    # Explicit cleanup — defensive against any connection-pool surprise.
    for p in (db_path, db_path.parent / "test.db-wal", db_path.parent / "test.db-shm"):
        if p.exists():
            p.unlink()


def _record(session_id: str, **overrides) -> dict:
    base = {
        "session_id": session_id,
        "topic": f"topic-{session_id}",
        "template": "host_guest",
        "created_at": f"2026-01-0{session_id[-1]}T00:00:00+00:00",
        "duration_seconds": 12.5,
        "segment_count": 3,
        "interruption_count": 1,
        "config_json": json.dumps({"version": 1}),
        "transcript_path": None,
        "audio_path": None,
        "fallback_count": None,
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# init_db
# ---------------------------------------------------------------------------


def test_init_db_creates_table_and_is_idempotent(isolated_db):
    """init_db must succeed twice without error and create exactly one table."""
    init_db()  # second call — idempotent
    import sqlite3

    conn = sqlite3.connect(str(isolated_db))
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'"
    ).fetchall()
    conn.close()
    assert [r[0] for r in rows] == ["sessions"]


def test_init_db_creates_parent_dir(tmp_path, monkeypatch):
    """Nested OPENTALK_DB_PATH must have its parent auto-created."""
    nested = tmp_path / "nested" / "deep" / "hist.db"
    monkeypatch.setenv("OPENTALK_DB_PATH", str(nested))
    init_db()
    assert nested.is_file()


# ---------------------------------------------------------------------------
# save / get
# ---------------------------------------------------------------------------


def test_save_then_get_roundtrips_all_columns(isolated_db):
    rec = _record("sess-1", topic="AI 对话", duration_seconds=42.0)
    save_session(rec)

    got = get_session("sess-1")
    assert got is not None
    assert got["session_id"] == "sess-1"
    assert got["topic"] == "AI 对话"
    assert got["template"] == "host_guest"
    assert got["duration_seconds"] == 42.0
    assert got["segment_count"] == 3
    assert got["interruption_count"] == 1
    assert json.loads(got["config_json"]) == {"version": 1}
    assert got["audio_path"] is None
    assert got["fallback_count"] is None


def test_save_upserts_on_same_session_id(isolated_db):
    """Re-saving the same session_id overwrites (INSERT OR REPLACE)."""
    save_session(_record("sess-1", topic="old topic"))
    save_session(_record("sess-1", topic="new topic", duration_seconds=99.0))

    got = get_session("sess-1")
    assert got is not None
    assert got["topic"] == "new topic"
    assert got["duration_seconds"] == 99.0
    assert count_sessions() == 1  # no duplicate row


def test_get_missing_returns_none(isolated_db):
    assert get_session("does-not-exist") is None


# ---------------------------------------------------------------------------
# list / count / search / pagination
# ---------------------------------------------------------------------------


def test_list_returns_newest_first(isolated_db):
    save_session(_record("a", created_at="2026-01-01T00:00:00+00:00"))
    save_session(_record("b", created_at="2026-01-05T00:00:00+00:00"))
    save_session(_record("c", created_at="2026-01-03T00:00:00+00:00"))

    rows = list_sessions()
    assert [r["session_id"] for r in rows] == ["b", "c", "a"]  # DESC by created_at
    assert count_sessions() == 3


def test_list_search_q_matches_topic_substring_case_insensitive(isolated_db):
    save_session(_record("a", topic="Machine Learning 基础"))
    save_session(_record("b", topic="machine vision 入门"))
    save_session(_record("c", topic="量子计算"))

    rows = list_sessions(q="machine")
    assert {r["session_id"] for r in rows} == {"a", "b"}

    rows = list_sessions(q="量子")
    assert [r["session_id"] for r in rows] == ["c"]


def test_list_filter_by_template_exact(isolated_db):
    save_session(_record("a", template="host_guest"))
    save_session(_record("b", template="debate"))
    save_session(_record("c", template="host_guest"))

    rows = list_sessions(template="host_guest")
    assert {r["session_id"] for r in rows} == {"a", "c"}
    assert count_sessions(template="host_guest") == 2


def test_list_q_and_template_combine(isolated_db):
    save_session(_record("a", topic="AI", template="host_guest"))
    save_session(_record("b", topic="AI", template="debate"))

    rows = list_sessions(q="AI", template="host_guest")
    assert [r["session_id"] for r in rows] == ["a"]


def test_list_pagination_limit_offset(isolated_db):
    for i in range(5):
        save_session(_record(f"s{i}", created_at=f"2026-01-0{i+1}T00:00:00+00:00"))

    page1 = list_sessions(limit=2, offset=0)
    page2 = list_sessions(limit=2, offset=2)
    assert [r["session_id"] for r in page1] == ["s4", "s3"]
    assert [r["session_id"] for r in page2] == ["s2", "s1"]
    # total reflects all matching rows, not just the page
    assert count_sessions() == 5


def test_list_limit_clamped_to_max(isolated_db):
    """limit over the internal cap is clamped, not raised."""
    save_session(_record("a"))
    rows = list_sessions(limit=10_000)
    assert len(rows) == 1


def test_count_empty_db_is_zero(isolated_db):
    assert count_sessions() == 0


# ---------------------------------------------------------------------------
# delete (row + files)
# ---------------------------------------------------------------------------


def test_delete_removes_row_and_files(isolated_db, tmp_path):
    t_file = tmp_path / "t.json"
    a_file = tmp_path / "a.wav"
    t_file.write_text("{}", encoding="utf-8")
    a_file.write_bytes(b"RIFF...")
    save_session(
        _record("sess-1", transcript_path=str(t_file), audio_path=str(a_file))
    )

    assert delete_session("sess-1") is True
    assert get_session("sess-1") is None
    assert not t_file.exists()
    assert not a_file.exists()


def test_delete_missing_files_is_not_an_error(isolated_db, tmp_path):
    """Row pointing at already-deleted files still deletes cleanly."""
    t_file = tmp_path / "gone.json"
    save_session(_record("sess-1", transcript_path=str(t_file)))
    # file never written / removed out of band
    assert delete_session("sess-1") is True
    assert get_session("sess-1") is None


def test_delete_missing_row_returns_false(isolated_db):
    assert delete_session("nope") is False


# ---------------------------------------------------------------------------
# update_audio_path (TTS completion hook)
# ---------------------------------------------------------------------------


def test_update_audio_path_persists(isolated_db):
    save_session(_record("sess-1"))
    ok = update_audio_path("sess-1", "transcripts/sess-1.tts.wav", fallback_count=2)
    assert ok is True

    got = get_session("sess-1")
    assert got["audio_path"] == "transcripts/sess-1.tts.wav"
    assert got["fallback_count"] == 2


def test_update_audio_path_missing_row_returns_false(isolated_db):
    ok = update_audio_path("ghost", "x.wav", 0)
    assert ok is False
