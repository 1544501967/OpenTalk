"""Tests for ``app.tts.mixer`` (plan P-TTS4 / R5 / R6)."""

from __future__ import annotations

import shutil
import struct

import pytest

from app.tts.mixer import (
    DEFAULT_OVERLAP_FADE_MS,
    MAX_TOTAL_MS,
    MixerConfigError,
    mix,
)
from app.tts.synthesizer import (
    InterruptionBoundary,
    SynthesizedSegment,
    SynthesisReport,
)


def _make_wav(duration_ms: int) -> bytes:
    rate = 8000
    n = int(rate * duration_ms / 1000)
    data = b"\x80\x00" * n  # non-zero so it isn't pure silence
    byte_rate = rate * 2
    return (
        b"RIFF"
        + struct.pack("<I", 4 + 8 + 16 + 8 + len(data))
        + b"WAVEfmt "
        + struct.pack("<IHHIIHH", 16, 1, 1, rate, byte_rate, 2, 16)
        + b"data"
        + struct.pack("<I", len(data))
        + data
    )


def _seg(order: int, duration_ms: int, message_id: str = "m1") -> SynthesizedSegment:
    return SynthesizedSegment(
        order=order,
        message_id=message_id,
        seg_order_in_msg=order,
        speaker="host",
        role="host",
        text="x" * max(1, duration_ms),
        audio=_make_wav(duration_ms),
        duration_ms=duration_ms,
    )


def _report(segments, boundaries=None) -> SynthesisReport:
    return SynthesisReport(
        segments=segments,
        boundaries=boundaries or [],
        total_segments=len(segments),
        fallback_count=0,
    )


# ---------------------------------------------------------------------------
# Plain concatenation
# ---------------------------------------------------------------------------


def test_plain_concat_duration_approximates_sum() -> None:
    report = _report([_seg(0, 1000), _seg(1, 800), _seg(2, 700)])
    result = mix(report)
    assert result.wav[:4] == b"RIFF"
    assert result.wav[8:12] == b"WAVE"
    assert abs(result.duration_ms - 2500) <= 100
    assert result.truncated is False


def test_empty_segments_returns_minimal_wav() -> None:
    result = mix(_report([]))
    assert result.wav[:4] == b"RIFF"
    assert result.duration_ms >= 1


# ---------------------------------------------------------------------------
# Interruption overlap (AC2)
# ---------------------------------------------------------------------------


def test_single_interruoverlap_shorter_than_plain() -> None:
    """AC2: an overlap boundary must shorten the total vs plain concatenation."""
    segments = [_seg(0, 1000), _seg(1, 800), _seg(2, 700)]
    plain = mix(_report(segments))
    overlapped = mix(
        _report(
            segments,
            boundaries=[InterruptionBoundary(target_global_order=0, by_global_order=1)],
        )
    )
    assert overlapped.duration_ms < plain.duration_ms
    # The shortening is roughly the clamped fade window.
    expected_fade = min(DEFAULT_OVERLAP_FADE_MS, 800 // 2)
    assert abs((plain.duration_ms - overlapped.duration_ms) - expected_fade) <= 120


def test_multiple_interruptions_each_shorten() -> None:
    segments = [_seg(0, 1000), _seg(1, 800), _seg(2, 1000), _seg(3, 800)]
    plain = mix(_report(segments))
    overlapped = mix(
        _report(
            segments,
            boundaries=[
                InterruptionBoundary(target_global_order=0, by_global_order=1),
                InterruptionBoundary(target_global_order=2, by_global_order=3),
            ],
        )
    )
    assert overlapped.duration_ms < plain.duration_ms
    assert overlapped.wav[:4] == b"RIFF"


# ---------------------------------------------------------------------------
# Defensive
# ---------------------------------------------------------------------------


def test_out_of_range_boundary_does_not_raise() -> None:
    """A boundary referencing a non-existent by-segment must not crash."""
    report = _report(
        [_seg(0, 500)],
        boundaries=[InterruptionBoundary(target_global_order=0, by_global_order=99)],
    )
    # by_global_order=99 is not in decoded map; the by_orders set still contains 99,
    # but no segment has order 99 so the overlap branch never fires. Must not raise.
    result = mix(report)
    assert result.wav[:4] == b"RIFF"


def test_long_session_truncated_at_cap() -> None:
    """Sessions over the 30-min cap are truncated and flagged."""
    # One giant segment exceeding the cap.
    report = _report([_seg(0, MAX_TOTAL_MS + 5000)])
    result = mix(report)
    assert result.truncated is True
    assert result.duration_ms <= MAX_TOTAL_MS


def test_ffmpeg_missing_raises_config_error(monkeypatch) -> None:
    """Probe must fail fast if ffmpeg isn't on PATH."""
    import app.tts.mixer as mixer_mod

    monkeypatch.setattr(mixer_mod, "_ffmpeg_probed", False)
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(MixerConfigError):
        mix(_report([_seg(0, 500)]))
