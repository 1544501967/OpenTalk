"""Tests for app.tts.timeline (per-segment time-axis persistence)."""

from __future__ import annotations

import json
from pathlib import Path

from app.tts.synthesizer import SynthesisReport, SynthesizedSegment
from app.tts.timeline import build_timeline, write_timeline


def _seg(
    order: int,
    text: str,
    speaker: str,
    duration_ms: int,
    *,
    is_silence_fallback: bool = False,
) -> SynthesizedSegment:
    return SynthesizedSegment(
        order=order,
        message_id=f"m{order}",
        seg_order_in_msg=0,
        speaker=speaker,
        role=speaker,
        text=text,
        audio=b"",
        duration_ms=duration_ms,
        is_silence_fallback=is_silence_fallback,
    )


def _report(*segs: SynthesizedSegment) -> SynthesisReport:
    return SynthesisReport(
        segments=list(segs),
        errors=[],
        boundaries=[],
        total_segments=len(segs),
        fallback_count=sum(1 for s in segs if s.is_silence_fallback),
    )


def test_build_timeline_cumulative_start_end() -> None:
    report = _report(_seg(0, "你好。", "host", 1000), _seg(1, "好的。", "guest", 2000))
    tl = build_timeline(report)
    assert len(tl) == 2
    assert tl[0]["start_ms"] == 0
    assert tl[0]["end_ms"] == 1000
    assert tl[1]["start_ms"] == 1000
    assert tl[1]["end_ms"] == 3000
    assert tl[1]["text"] == "好的。"
    assert tl[1]["speaker"] == "guest"


def test_build_timeline_empty_report() -> None:
    assert build_timeline(_report()) == []


def test_build_timeline_includes_silence_fallback_flag() -> None:
    report = _report(_seg(0, "真句。", "host", 500, is_silence_fallback=True))
    tl = build_timeline(report)
    assert tl[0]["is_silence_fallback"] is True
    assert tl[0]["end_ms"] == 500


def test_build_timeline_omits_audio_bytes() -> None:
    report = _report(_seg(0, "x", "host", 100))
    tl = build_timeline(report)
    assert "audio" not in tl[0]


def test_write_timeline_json_shape(tmp_path: Path) -> None:
    report = _report(_seg(0, "你好。", "host", 1000), _seg(1, "好的。", "guest", 2000))
    path = write_timeline(report, "s1", tmp_path)
    assert path.name == "s1.tts.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["session_id"] == "s1"
    assert data["total_duration_ms"] == 3000
    assert data["segment_count"] == 2
    assert len(data["segments"]) == 2
    assert data["segments"][1]["start_ms"] == 1000


def test_write_timeline_empty_total_zero(tmp_path: Path) -> None:
    path = write_timeline(_report(), "s2", tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["total_duration_ms"] == 0
    assert data["segments"] == []
