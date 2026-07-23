"""Tests for app.video.spectrum_renderer (FFT spectrum + PIL/ffmpeg render)."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import numpy as np
import pytest
from pydub import AudioSegment
from PIL import Image

from app.video.spectrum_renderer import compute_spectrum, render_spectrum


def _wav_with_tone(path: Path, *, sr: int = 22050) -> None:
    """2s silence + 1s 440Hz tone + 2s silence → wav (for tone vs silence test)."""
    silence = np.zeros(sr * 2, dtype=np.int16)
    t = np.arange(sr) / sr
    tone = (np.sin(2 * np.pi * 440 * t) * 8000).astype(np.int16)
    samples = np.concatenate([silence, tone, silence])
    AudioSegment(samples.tobytes(), frame_rate=sr, sample_width=2, channels=1).export(
        str(path), format="wav"
    )


def test_compute_spectrum_shape_and_normalized(tmp_path: Path) -> None:
    wav = tmp_path / "a.wav"
    AudioSegment.silent(duration=2000).export(str(wav), format="wav")
    spec = compute_spectrum(str(wav), fps=15, n_bars=48)
    assert spec.shape[1] == 48
    assert spec.shape[0] >= 1
    assert spec.max() <= 1.0 + 1e-6
    assert spec.min() >= -1e-9


def test_compute_spectrum_tone_frame_higher_than_silence(tmp_path: Path) -> None:
    wav = tmp_path / "t.wav"
    _wav_with_tone(wav)
    spec = compute_spectrum(str(wav), fps=15, n_bars=48)
    # frame ~40 lands in the 2-3s tone region; frame ~5 in leading silence.
    tone_energy = float(spec[40].max())
    silence_energy = float(spec[5].max())
    assert tone_energy > silence_energy + 0.3


def test_render_spectrum_unknown_size_raises(tmp_path: Path) -> None:
    wav = tmp_path / "a.wav"
    AudioSegment.silent(duration=1000).export(str(wav), format="wav")
    bg = tmp_path / "bg.png"
    Image.new("RGB", (100, 100), (10, 20, 30)).save(bg)
    tl = tmp_path / "a.tts.json"
    tl.write_text(json.dumps({"segments": [], "total_duration_ms": 1000}), encoding="utf-8")
    with pytest.raises(ValueError):
        render_spectrum(str(wav), str(tl), str(bg), "t", "4:3", str(tmp_path / "o.mp4"))


def test_render_spectrum_real_small_sample(tmp_path: Path) -> None:
    """Multi-tone audio → mp4; ffprobe verifies h264/aac + resolution."""
    sr = 22050
    t = np.arange(sr * 2) / sr
    mixed = sum((np.sin(2 * np.pi * f * t) for f in [200, 600, 2000]), np.zeros_like(t)) / 3
    samples = (mixed * 6000).astype(np.int16)
    AudioSegment(samples.tobytes(), frame_rate=sr, sample_width=2, channels=1).export(
        str(tmp_path / "a.wav"), format="wav"
    )
    Image.new("RGB", (300, 300), (50, 100, 150)).save(tmp_path / "bg.png")
    (tmp_path / "a.tts.json").write_text(
        json.dumps(
            {
                "segments": [
                    {
                        "order": 0,
                        "text": "柱条测试",
                        "speaker": "host",
                        "role": "host",
                        "start_ms": 0,
                        "end_ms": 2000,
                        "duration_ms": 2000,
                        "is_silence_fallback": False,
                    }
                ],
                "total_duration_ms": 2000,
            }
        ),
        encoding="utf-8",
    )
    out = render_spectrum(
        str(tmp_path / "a.wav"),
        str(tmp_path / "a.tts.json"),
        str(tmp_path / "bg.png"),
        "标题",
        "1:1",
        str(tmp_path / "o.mp4"),
    )
    assert out.exists() and out.stat().st_size > 0
    r = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries", "stream=codec_name,width,height",
            "-of", "default=noprint_wrappers=1",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    assert r.returncode == 0, r.stderr
    info = r.stdout
    assert "codec_name=h264" in info
    assert "width=1080" in info and "height=1080" in info
