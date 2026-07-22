"""Integration tests for the session-history HTTP API (app.routers.sessions).

Seeds the SQLite store directly via ``save_session`` (pointed at a tmp db),
then exercises the FastAPI router through ``TestClient``: list + search,
detail (+404), audio streaming, and delete (+404 + file removal).

The real ``data/opentalk.db`` and ``transcripts/`` are never touched —
``OPENTALK_DB_PATH`` and the transcript/audio file locations all live under
pytest's ``tmp_path``.
"""

from __future__ import annotations

import json
import struct

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.storage.db import init_db, save_session


@pytest.fixture
def history_env(tmp_path, monkeypatch):
    """Isolate both the sqlite db and the transcript/audio files to tmp_path."""
    monkeypatch.setenv("OPENTALK_DB_PATH", str(tmp_path / "hist.db"))
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    init_db()
    client = TestClient(main_mod.app)
    return {"client": client, "tmp": tmp_path, "transcripts": transcripts}


def _wav_bytes() -> bytes:
    data = b"\x00\x00" * 100
    return (
        b"RIFF"
        + struct.pack("<I", 4 + 8 + 16 + 8 + len(data))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )


def _write_transcript(transcripts_dir, session_id: str, topic: str = "测试") -> str:
    """Write a minimal production-view transcript JSON; return its path."""
    payload = {
        "session_id": session_id,
        "topic": topic,
        "template": "host_guest",
        "messages": [
            {
                "id": "m1",
                "speaker": "host",
                "role": "主持人",
                "content": "你好。",
                "segments": [
                    {"order": 0, "text": "你好。", "event_seq": 1, "config_version": 1}
                ],
            }
        ],
        "interruptions": [],
    }
    path = transcripts_dir / f"{session_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return str(path)


def _seed(history_env, session_id: str, **overrides) -> dict:
    """Save one history row; writes the referenced transcript file too."""
    transcripts = history_env["transcripts"]
    transcript_path = _write_transcript(transcripts, session_id)
    record = {
        "session_id": session_id,
        "topic": f"topic-{session_id}",
        "template": "host_guest",
        "created_at": f"2026-01-0{session_id[-1]}T00:00:00+00:00",
        "duration_seconds": 10.0,
        "segment_count": 2,
        "interruption_count": 0,
        "config_json": json.dumps({"version": 1}),
        "transcript_path": transcript_path,
        "audio_path": None,
        "fallback_count": None,
    }
    record.update(overrides)
    save_session(record)
    return record


# ---------------------------------------------------------------------------
# GET /api/sessions (list + search)
# ---------------------------------------------------------------------------


def test_list_returns_seeded_sessions_with_total(history_env):
    _seed(history_env, "sess1")
    _seed(history_env, "sess2")

    r = history_env["client"].get("/api/sessions")
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 2
    ids = {s["session_id"] for s in body["sessions"]}
    assert ids == {"sess1", "sess2"}
    # list payload carries the summary fields + has_audio flag, not transcript
    sample = body["sessions"][0]
    assert set(sample.keys()) == {
        "session_id",
        "topic",
        "template",
        "created_at",
        "duration_seconds",
        "segment_count",
        "interruption_count",
        "has_audio",
    }
    assert sample["has_audio"] is False


def test_list_search_by_topic(history_env):
    _seed(history_env, "a", topic="机器学习导论")
    _seed(history_env, "b", topic="量子力学")

    r = history_env["client"].get("/api/sessions", params={"q": "机器"})
    assert r.status_code == 200
    body = r.json()
    assert body["total"] == 1
    assert body["sessions"][0]["session_id"] == "a"


def test_list_filter_by_template(history_env):
    _seed(history_env, "a", template="host_guest")
    _seed(history_env, "b", template="debate")

    r = history_env["client"].get("/api/sessions", params={"template": "debate"})
    body = r.json()
    assert body["total"] == 1
    assert body["sessions"][0]["session_id"] == "b"


def test_list_empty_db_returns_zero(history_env):
    r = history_env["client"].get("/api/sessions")
    assert r.json() == {"sessions": [], "total": 0}


# ---------------------------------------------------------------------------
# GET /api/sessions/{id} (detail)
# ---------------------------------------------------------------------------


def test_get_detail_returns_transcript_and_meta(history_env):
    _seed(history_env, "sess1", topic="深度访谈", duration_seconds=33.0)
    r = history_env["client"].get("/api/sessions/sess1")
    assert r.status_code == 200
    body = r.json()
    assert body["session_id"] == "sess1"
    assert body["topic"] == "深度访谈"
    assert body["duration_seconds"] == 33.0
    assert body["config"] == {"version": 1}
    assert body["has_audio"] is False
    assert body["audio_url"] is None
    assert body["transcript"]["session_id"] == "sess1"
    assert body["transcript"]["messages"][0]["content"] == "你好。"


def test_get_detail_404_when_missing(history_env):
    r = history_env["client"].get("/api/sessions/ghost")
    assert r.status_code == 404


def test_get_detail_400_on_bad_session_id(history_env):
    # ``bad.id`` is a single path segment (so it reaches the route) but the
    # ``.`` fails the session-id whitelist → 400. ``/`` / ``..`` get
    # normalized by the HTTP layer before the route, so they cannot reach
    # the validator and are not the case under test here.
    r = history_env["client"].get("/api/sessions/bad.id")
    assert r.status_code == 400


# ---------------------------------------------------------------------------
# GET /api/sessions/{id}/audio
# ---------------------------------------------------------------------------


def test_get_audio_streams_wav_when_available(history_env):
    wav = history_env["transcripts"] / "sess1.tts.wav"
    wav.write_bytes(_wav_bytes())
    _seed(history_env, "sess1", audio_path=str(wav))

    r = history_env["client"].get("/api/sessions/sess1/audio")
    assert r.status_code == 200
    assert r.headers["content-type"].startswith("audio/")
    assert r.content[:4] == b"RIFF"
    # detail endpoint should now advertise the audio_url + has_audio
    detail = history_env["client"].get("/api/sessions/sess1").json()
    assert detail["has_audio"] is True
    assert detail["audio_url"] == "/api/sessions/sess1/audio"


def test_get_audio_404_when_no_audio_recorded(history_env):
    _seed(history_env, "sess1")  # audio_path=None
    r = history_env["client"].get("/api/sessions/sess1/audio")
    assert r.status_code == 404


def test_get_audio_404_when_session_missing(history_env):
    r = history_env["client"].get("/api/sessions/ghost/audio")
    assert r.status_code == 404


# ---------------------------------------------------------------------------
# DELETE /api/sessions/{id}
# ---------------------------------------------------------------------------


def test_delete_removes_row_and_transcript_file(history_env):
    rec = _seed(history_env, "sess1")
    transcript_file = history_env["tmp"] / "transcripts" / "sess1.json"
    assert transcript_file.is_file()

    r = history_env["client"].delete("/api/sessions/sess1")
    assert r.status_code == 200
    assert r.json() == {"ok": True}

    # row gone
    assert history_env["client"].get("/api/sessions/sess1").status_code == 404
    # transcript file gone
    assert not transcript_file.exists()
    # list reflects the removal
    assert history_env["client"].get("/api/sessions").json()["total"] == 0


def test_delete_also_removes_audio_file(history_env):
    wav = history_env["transcripts"] / "sess1.tts.wav"
    wav.write_bytes(_wav_bytes())
    _seed(history_env, "sess1", audio_path=str(wav))

    r = history_env["client"].delete("/api/sessions/sess1")
    assert r.status_code == 200
    assert not wav.exists()


def test_delete_404_when_missing(history_env):
    r = history_env["client"].delete("/api/sessions/ghost")
    assert r.status_code == 404
