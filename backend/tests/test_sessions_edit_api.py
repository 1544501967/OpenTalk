"""Integration tests for PUT /api/sessions/{id}/transcript (transcript edit).

Reuses the history_env pattern from test_sessions_api.py (isolated sqlite db
+ tmp transcripts dir + TestClient). The seeded transcript carries a full
``config`` (an ``InterruptConfig`` model_dump) because the endpoint validates
the rebuilt transcript with ``SessionTranscript.model_validate``.
"""

from __future__ import annotations

import json
import struct

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.config import InterruptConfig
from app.storage.db import init_db, save_session


@pytest.fixture
def history_env(tmp_path, monkeypatch):
    monkeypatch.setenv("OPENTALK_DB_PATH", str(tmp_path / "edit.db"))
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
    payload = {
        "session_id": session_id,
        "topic": topic,
        "template": "host_guest",
        "config": InterruptConfig().model_dump(mode="json"),
        "agents": [
            {"id": "host", "role": "主持人", "persona": "p", "stance": "s", "interrupt_tendency": 0.2},
            {"id": "guest", "role": "嘉宾", "persona": "p", "stance": "s", "interrupt_tendency": 0.3},
        ],
        "messages": [
            {
                "id": "m1",
                "speaker": "host",
                "role": "主持人",
                "content": "你好。",
                "segments": [{"order": 0, "text": "你好。", "event_seq": 0, "config_version": 1}],
                "timestamp": 0.0,
            }
        ],
        "interruptions": [],
        "metrics": {"total_interruptions": 0, "avg_segments_per_turn": 0.0, "duration_seconds": 0.0},
    }
    path = transcripts_dir / f"{session_id}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return str(path)


def _seed(history_env, session_id: str, **overrides) -> dict:
    transcript_path = _write_transcript(history_env["transcripts"], session_id)
    record = {
        "session_id": session_id,
        "topic": f"topic-{session_id}",
        "template": "host_guest",
        "created_at": f"2026-01-0{session_id[-1]}T00:00:00+00:00",
        "duration_seconds": 10.0,
        "segment_count": 1,
        "interruption_count": 0,
        "config_json": json.dumps({"version": 1}),
        "transcript_path": transcript_path,
        "audio_path": None,
        "fallback_count": None,
    }
    record.update(overrides)
    save_session(record)
    return record


def _edit_body() -> dict:
    return {
        "messages": [
            {"speaker": "host", "segments": [{"text": "合并后的整句。"}]},
            {"speaker": "guest", "segments": [{"text": "回应。"}]},
        ]
    }


# ---------------------------------------------------------------------------
# PUT success path
# ---------------------------------------------------------------------------


def test_put_overwrites_transcript_and_clears_stale_audio(history_env):
    wav = history_env["transcripts"] / "sess1.tts.wav"
    wav.write_bytes(_wav_bytes())
    _seed(history_env, "sess1", segment_count=1, audio_path=str(wav))
    assert wav.is_file()

    r = history_env["client"].put("/api/sessions/sess1/transcript", json=_edit_body())
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["segment_count"] == 2  # one segment per edited message
    assert body["wav_cleared"] is True

    # transcript file now holds the edited content
    on_disk = json.loads((history_env["transcripts"] / "sess1.json").read_text(encoding="utf-8"))
    assert [m["speaker"] for m in on_disk["messages"]] == ["host", "guest"]
    assert on_disk["messages"][0]["segments"][0]["text"] == "合并后的整句。"

    # stale wav gone; history row reflects cleared audio + new segment_count
    assert not wav.exists()
    detail = history_env["client"].get("/api/sessions/sess1").json()
    assert detail["has_audio"] is False
    assert detail["audio_url"] is None
    assert detail["segment_count"] == 2


def test_put_preserves_template_config_agents_metrics(history_env):
    _seed(history_env, "sess1")
    r = history_env["client"].put("/api/sessions/sess1/transcript", json=_edit_body())
    assert r.status_code == 200
    on_disk = json.loads((history_env["transcripts"] / "sess1.json").read_text(encoding="utf-8"))
    assert on_disk["template"] == "host_guest"
    assert on_disk["config"]["version"] == InterruptConfig().model_dump(mode="json")["version"]
    assert len(on_disk["agents"]) == 2
    assert on_disk["metrics"] == {"total_interruptions": 0, "avg_segments_per_turn": 0.0, "duration_seconds": 0.0}


def test_put_then_get_returns_new_transcript(history_env):
    _seed(history_env, "sess1")
    history_env["client"].put("/api/sessions/sess1/transcript", json=_edit_body())
    detail = history_env["client"].get("/api/sessions/sess1").json()
    msgs = detail["transcript"]["messages"]
    assert [m["speaker"] for m in msgs] == ["host", "guest"]
    assert msgs[1]["segments"][0]["text"] == "回应。"


def test_put_is_idempotent_overwrite(history_env):
    _seed(history_env, "sess1")
    body_a = {"messages": [{"speaker": "host", "segments": [{"text": "第一次。"}]}]}
    body_b = {"messages": [{"speaker": "host", "segments": [{"text": "第二次。"}]}]}
    assert history_env["client"].put("/api/sessions/sess1/transcript", json=body_a).status_code == 200
    assert history_env["client"].put("/api/sessions/sess1/transcript", json=body_b).status_code == 200
    on_disk = json.loads((history_env["transcripts"] / "sess1.json").read_text(encoding="utf-8"))
    assert on_disk["messages"][0]["segments"][0]["text"] == "第二次。"


# ---------------------------------------------------------------------------
# Error paths
# ---------------------------------------------------------------------------


def test_put_404_when_session_missing(history_env):
    r = history_env["client"].put("/api/sessions/ghost/transcript", json=_edit_body())
    assert r.status_code == 404


def test_put_404_when_transcript_path_missing(history_env):
    _seed(history_env, "sess1", transcript_path=None)
    r = history_env["client"].put("/api/sessions/sess1/transcript", json=_edit_body())
    assert r.status_code == 404


def test_put_404_when_transcript_file_missing(history_env):
    _seed(history_env, "sess1")
    (history_env["transcripts"] / "sess1.json").unlink()
    r = history_env["client"].put("/api/sessions/sess1/transcript", json=_edit_body())
    assert r.status_code == 404


def test_put_400_on_invalid_session_id(history_env):
    r = history_env["client"].put("/api/sessions/bad.id/transcript", json=_edit_body())
    assert r.status_code == 400


def test_put_400_on_empty_payload(history_env):
    _seed(history_env, "sess1")
    r = history_env["client"].put("/api/sessions/sess1/transcript", json={"messages": []})
    assert r.status_code == 400
