"""Integration tests for the async TTS job API (plan P-TTS5 / R2).

The real MiMo endpoint is never called — ``app.main.synthesize_session`` is
monkeypatched with an in-memory fake. We exercise the full job lifecycle:

* ``POST /api/tts/{session_id}`` → 202 + ``{job_id}``,
* poll ``GET /api/tts/jobs/{job_id}`` until ``done``,
* ``GET /api/tts/{session_id}/download`` streams the wav,

plus the 404 / 400 / auth-failure / high-silence-warning branches.

A single ``TestClient`` is reused across POST → poll → GET so the background
``asyncio.create_task`` (which lives on the portal's event loop) keeps running
between synchronous requests.
"""

from __future__ import annotations

import json
import struct
import time

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
from app.tts.mimo_client import MimoAuthError
from app.tts.synthesizer import SynthesisReport


def _wav_bytes() -> bytes:
    data = b"\x00\x00" * 800
    return (
        b"RIFF"
        + struct.pack("<I", 4 + 8 + 16 + 8 + len(data))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, 8000, 16000, 2, 16)
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )


def _write_transcript(transcripts_dir, session_id: str) -> None:
    transcripts_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "session_id": session_id,
        "topic": "测试",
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
    (transcripts_dir / f"{session_id}.json").write_text(
        json.dumps(payload, ensure_ascii=False), encoding="utf-8"
    )


@pytest.fixture
def tts_env(tmp_path, monkeypatch):
    """Point the app at an isolated transcripts dir and clear the job registry."""
    transcripts_dir = tmp_path / "transcripts"
    monkeypatch.setattr(main_mod, "TRANSCRIPTS_DIR", transcripts_dir)
    main_mod._TTS_JOBS.clear()
    return transcripts_dir


def _poll(client, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = client.get(f"/api/tts/jobs/{job_id}")
        assert r.status_code == 200, r.text
        body = r.json()
        if body["status"] != "pending":
            return body
        time.sleep(0.02)
    raise AssertionError(f"job {job_id} did not leave pending state in {timeout}s")


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


def test_post_returns_job_id_then_poll_done_then_download(tts_env, monkeypatch):
    _write_transcript(tts_env, "sess-ok")
    wav = _wav_bytes()

    async def _fake_session(transcript, **kwargs):
        return (wav, SynthesisReport(total_segments=1, fallback_count=0))

    monkeypatch.setattr(main_mod, "synthesize_session", _fake_session)

    client = TestClient(main_mod.app)
    r = client.post("/api/tts/sess-ok")
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    assert job_id

    body = _poll(client, job_id)
    assert body["status"] == "done"
    assert body["audio_url"] == "/api/tts/sess-ok/download"
    assert body["total_segments"] == 1
    assert body["fallback_count"] == 0
    assert body["warnings"] == []

    dl = client.get("/api/tts/sess-ok/download")
    assert dl.status_code == 200
    assert dl.headers["content-type"] == "audio/wav"
    assert dl.content[:4] == b"RIFF"
    # the wav actually landed on disk via the atomic write
    assert (tts_env / "sess-ok.tts.wav").is_file()


def test_high_silence_ratio_emits_warning(tts_env, monkeypatch):
    _write_transcript(tts_env, "sess-warn")

    async def _fake_session(transcript, **kwargs):
        # 4/10 fallback → ratio 0.4 > 0.3 threshold
        return (b"", SynthesisReport(total_segments=10, fallback_count=4))

    monkeypatch.setattr(main_mod, "synthesize_session", _fake_session)

    client = TestClient(main_mod.app)
    job_id = client.post("/api/tts/sess-warn").json()["job_id"]
    body = _poll(client, job_id)
    assert body["status"] == "done"
    assert "high_silence_ratio" in body["warnings"]


# ---------------------------------------------------------------------------
# Error branches
# ---------------------------------------------------------------------------


def test_post_unknown_session_404(tts_env):
    client = TestClient(main_mod.app)
    r = client.post("/api/tts/does-not-exist")
    assert r.status_code == 404


def test_post_invalid_session_id_400(tts_env):
    client = TestClient(main_mod.app)
    # "--" is a single path segment but fails the whitelist (first char must
    # be alphanumeric) → 400 from the route handler.
    r = client.post("/api/tts/--")
    assert r.status_code == 400


def test_auth_failure_marks_job_failed(tts_env, monkeypatch):
    _write_transcript(tts_env, "sess-auth")

    async def _fake_session(transcript, **kwargs):
        raise MimoAuthError("bad key")

    monkeypatch.setattr(main_mod, "synthesize_session", _fake_session)

    client = TestClient(main_mod.app)
    job_id = client.post("/api/tts/sess-auth").json()["job_id"]
    body = _poll(client, job_id)
    assert body["status"] == "failed"
    assert body["error_code"] == "auth"


def test_poll_unknown_job_404(tts_env):
    client = TestClient(main_mod.app)
    r = client.get("/api/tts/jobs/nonexistent-job")
    assert r.status_code == 404


def test_download_missing_audio_404(tts_env):
    _write_transcript(tts_env, "sess-nodl")
    client = TestClient(main_mod.app)
    r = client.get("/api/tts/sess-nodl/download")
    assert r.status_code == 404
