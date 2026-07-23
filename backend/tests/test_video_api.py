"""Integration tests for /api/video (CD video generation job).

Isolated sqlite + tmp transcripts dir. ``render_video`` is mocked so tests
don't invoke ffmpeg; they verify the job lifecycle (POST → poll → download),
multipart cover handling, and the 404/400 paths.
"""

from __future__ import annotations

import json
import struct
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import app.main as main_mod
import app.routers.video as video_mod
from app.storage.db import init_db, save_session


@pytest.fixture
def env(tmp_path: Path, monkeypatch) -> dict:
    monkeypatch.setenv("OPENTALK_DB_PATH", str(tmp_path / "v.db"))
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    init_db()
    return {"client": TestClient(main_mod.app), "tmp": tmp_path, "transcripts": transcripts}


def _wav() -> bytes:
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


def _seed(env: dict, sid: str = "sess1") -> None:
    tr = env["transcripts"]
    (tr / f"{sid}.tts.wav").write_bytes(_wav())
    (tr / f"{sid}.tts.json").write_text(
        json.dumps(
            {
                "session_id": sid,
                "total_duration_ms": 1000,
                "segment_count": 1,
                "segments": [
                    {
                        "order": 0,
                        "text": "你好",
                        "speaker": "host",
                        "role": "host",
                        "start_ms": 0,
                        "end_ms": 1000,
                        "duration_ms": 1000,
                        "is_silence_fallback": False,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    (tr / f"{sid}.json").write_text(
        json.dumps({"session_id": sid, "topic": "测试话题"}), encoding="utf-8"
    )
    save_session(
        {
            "session_id": sid,
            "topic": "测试话题",
            "template": "host_guest",
            "created_at": "2026-01-01T00:00:00+00:00",
            "duration_seconds": 1.0,
            "segment_count": 1,
            "interruption_count": 0,
            "config_json": "{}",
            "transcript_path": str(tr / f"{sid}.json"),
            "audio_path": str(tr / f"{sid}.tts.wav"),
            "fallback_count": None,
        }
    )


def _mock_render_ok(monkeypatch) -> None:
    async def fake(audio, timeline, cover, title, size, out, **kw):
        Path(out).write_bytes(b"FAKE_MP4")
        return Path(out)

    monkeypatch.setattr(video_mod, "render_video", fake)


def _poll(client: TestClient, job_id: str, timeout: float = 5.0) -> dict:
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        r = client.get(f"/api/video/jobs/{job_id}")
        last = r.json()
        if last.get("status") in ("done", "failed"):
            return last
        time.sleep(0.05)
    return last


def test_post_starts_job_then_download(env, monkeypatch) -> None:
    _mock_render_ok(monkeypatch)
    _seed(env)
    r = env["client"].post(
        "/api/video/sess1",
        files={"cover": ("c.png", b"PNG_BYTES", "image/png")},
        data={"size": "9:16"},
    )
    assert r.status_code == 202
    job_id = r.json()["job_id"]
    done = _poll(env["client"], job_id)
    assert done["status"] == "done"
    assert done["video_url"].endswith("size=9:16")
    # cover saved to transcript dir
    assert (env["transcripts"] / "sess1.cover.png").exists()
    # download returns the rendered mp4
    dl = env["client"].get("/api/video/sess1/download?size=9:16")
    assert dl.status_code == 200
    assert dl.content == b"FAKE_MP4"


def test_post_404_session_missing(env, monkeypatch) -> None:
    _mock_render_ok(monkeypatch)
    r = env["client"].post(
        "/api/video/ghost",
        files={"cover": ("c.png", b"x", "image/png")},
        data={"size": "9:16"},
    )
    assert r.status_code == 404


def test_post_404_when_audio_missing(env, monkeypatch) -> None:
    _mock_render_ok(monkeypatch)
    _seed(env)
    (env["transcripts"] / "sess1.tts.wav").unlink()
    r = env["client"].post(
        "/api/video/sess1",
        files={"cover": ("c.png", b"x", "image/png")},
        data={"size": "9:16"},
    )
    assert r.status_code == 404


def test_post_400_bad_size(env, monkeypatch) -> None:
    _mock_render_ok(monkeypatch)
    _seed(env)
    r = env["client"].post(
        "/api/video/sess1",
        files={"cover": ("c.png", b"x", "image/png")},
        data={"size": "4:3"},
    )
    assert r.status_code == 400


def test_get_job_404_unknown(env) -> None:
    r = env["client"].get("/api/video/jobs/ghost")
    assert r.status_code == 404


def test_post_render_failure_surfaces_error(env, monkeypatch) -> None:
    async def bad(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(video_mod, "render_video", bad)
    _seed(env)
    r = env["client"].post(
        "/api/video/sess1",
        files={"cover": ("c.png", b"x", "image/png")},
        data={"size": "9:16"},
    )
    done = _poll(env["client"], r.json()["job_id"])
    assert done["status"] == "failed"
    assert "boom" in done["error"]


def test_post_spectrum_template_routes_template(env, monkeypatch) -> None:
    captured: dict = {}

    async def fake(audio, timeline, cover, title, size, out, **kw):
        captured["kw"] = kw
        Path(out).write_bytes(b"FAKE_MP4")
        return Path(out)

    monkeypatch.setattr(video_mod, "render_video", fake)
    _seed(env)
    r = env["client"].post(
        "/api/video/sess1",
        files={"cover": ("c.png", b"x", "image/png")},
        data={"size": "9:16", "template": "spectrum"},
    )
    assert r.status_code == 202
    assert r.json()["template"] == "spectrum"
    done = _poll(env["client"], r.json()["job_id"])
    assert done["status"] == "done"
    assert done["template"] == "spectrum"
    assert captured["kw"].get("template") == "spectrum"
    # download by template+size
    dl = env["client"].get("/api/video/sess1/download?template=spectrum&size=9:16")
    assert dl.status_code == 200
    assert dl.content == b"FAKE_MP4"


def test_post_400_bad_template(env, monkeypatch) -> None:
    _mock_render_ok(monkeypatch)
    _seed(env)
    r = env["client"].post(
        "/api/video/sess1",
        files={"cover": ("c.png", b"x", "image/png")},
        data={"size": "9:16", "template": "vinyl"},
    )
    assert r.status_code == 400
