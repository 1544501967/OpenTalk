"""Tests for app.video.renderer (ffmpeg command assembly + real small sample)."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from pydub import AudioSegment
from PIL import Image

from app.video.renderer import VIDEO_PRESETS, render_video


def _write_assets(tmp_path: Path) -> tuple[Path, Path, Path]:
    audio = tmp_path / "a.wav"
    AudioSegment.silent(duration=2000).export(audio, format="wav")
    cover = tmp_path / "cover.png"
    Image.new("RGB", (300, 300), (120, 80, 200)).save(cover)
    timeline = tmp_path / "a.tts.json"
    timeline.write_text(
        json.dumps(
            {
                "session_id": "a",
                "total_duration_ms": 2000,
                "segment_count": 2,
                "segments": [
                    {
                        "order": 0,
                        "text": "第一句。",
                        "speaker": "host",
                        "role": "host",
                        "start_ms": 0,
                        "end_ms": 1000,
                        "duration_ms": 1000,
                        "is_silence_fallback": False,
                    },
                    {
                        "order": 1,
                        "text": "第二句。",
                        "speaker": "guest",
                        "role": "guest",
                        "start_ms": 1000,
                        "end_ms": 2000,
                        "duration_ms": 1000,
                        "is_silence_fallback": False,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    return audio, timeline, cover


def test_video_presets_cover_three_sizes() -> None:
    assert set(VIDEO_PRESETS.keys()) == {"9:16", "1:1", "16:9"}
    for preset in VIDEO_PRESETS.values():
        assert {"w", "h", "cd", "font", "title_y"} <= set(preset.keys())


def test_render_video_unknown_size_raises(tmp_path: Path) -> None:
    audio, timeline, cover = _write_assets(tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(
            render_video(str(audio), str(timeline), str(cover), "t", "4:3", tmp_path / "o.mp4")
        )


def test_render_video_builds_ffmpeg_filter(tmp_path: Path, monkeypatch) -> None:
    audio, timeline, cover = _write_assets(tmp_path)
    captured: dict = {}

    class _FakeProc:
        returncode = 0

        async def communicate(self):
            return (b"", b"")

    async def _fake_exec(*args, **kw):
        captured["args"] = args
        return _FakeProc()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    asyncio.run(
        render_video(str(audio), str(timeline), str(cover), "话题标题", "9:16", tmp_path / "o.mp4")
    )

    args = captured["args"]
    assert args[0] == "ffmpeg"
    assert "-filter_complex" in args
    fc = args[args.index("-filter_complex") + 1]
    assert "rotate" in fc and "2*PI*t" in fc  # CD spins
    assert "overlay" in fc
    assert "between(t,0.000,1.000)" in fc  # segment 1 time window
    assert "between(t,1.000,2.000)" in fc  # segment 2 time window
    # 3 video inputs (cd, title, sub) + 1 audio, plus the 2nd subtitle pane = 5 inputs
    input_count = args.count("-i")
    assert input_count == 5


def test_render_video_real_small_sample(tmp_path: Path) -> None:
    """End-to-end: actually invoke ffmpeg and verify the mp4 is valid."""
    audio, timeline, cover = _write_assets(tmp_path)
    out = asyncio.run(
        render_video(str(audio), str(timeline), str(cover), "真实渲染", "1:1", tmp_path / "o.mp4")
    )
    assert out.exists() and out.stat().st_size > 0
    r = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_name,codec_type,width,height",
            "-of", "default=noprint_wrappers=1",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    info = r.stdout
    assert "codec_name=h264" in info
    assert "codec_name=aac" in info
    assert "width=1080" in info and "height=1080" in info


def test_render_video_spectrum_dispatches_to_render_spectrum(tmp_path, monkeypatch) -> None:
    """template='spectrum' must route to render_spectrum (CD path untouched)."""
    import app.video.spectrum_renderer as sp

    audio, timeline, cover = _write_assets(tmp_path)
    captured: dict = {}

    def fake(*a, **k):
        captured["args"] = a
        captured["kwargs"] = k
        Path(a[-1]).write_bytes(b"SPECTRUM_MP4")
        return Path(a[-1])

    monkeypatch.setattr(sp, "render_spectrum", fake)
    out = asyncio.run(
        render_video(
            str(audio), str(timeline), str(cover), "话题", "9:16",
            str(tmp_path / "o.mp4"), template="spectrum",
        )
    )
    assert captured["args"][0] == str(audio)  # audio_path forwarded
    assert captured["args"][4] == "9:16"  # size forwarded
    assert out.read_bytes() == b"SPECTRUM_MP4"


def test_render_video_unknown_template_raises(tmp_path) -> None:
    audio, timeline, cover = _write_assets(tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(
            render_video(
                str(audio), str(timeline), str(cover), "t", "9:16",
                str(tmp_path / "o.mp4"), template="vinyl",
            )
        )
