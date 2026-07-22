"""Tests for ``app.tts.synthesizer`` (plan P-TTS2 / R5 / R6)."""

from __future__ import annotations

import base64
import struct
from typing import Optional

import pytest

from app.tts.synthesizer import (
    SILENCE_MS_PER_CHAR,
    SynthesisReport,
    synthesize_transcript,
)


# ---------------------------------------------------------------------------
# Fixtures: a fake mimo client + tiny wav generator
# ---------------------------------------------------------------------------


def _make_wav(duration_ms: int = 50) -> bytes:
    rate = 8000
    n = int(rate * duration_ms / 1000)
    data = b"\x00\x00" * n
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


class _FakeMimo:
    """Fake of :func:`synthesize_segment` — returns canned wav, can fail per call."""

    def __init__(self, fail_indices: Optional[set[int]] = None) -> None:
        self.fail_indices = fail_indices or set()
        self.calls: list[tuple[str, str, str]] = []
        self._i = 0

    async def __call__(self, text: str, voice: str, tone: str, *, client=None) -> bytes:
        idx = self._i
        self._i += 1
        self.calls.append((text, voice, tone))
        if idx in self.fail_indices:
            raise RuntimeError(f"synthesis failed at #{idx}")
        return _make_wav(50)


def _msg(mid: str, speaker: str, role: str, texts: list[str]) -> dict:
    return {
        "id": mid,
        "speaker": speaker,
        "role": role,
        "content": "".join(texts),
        "segments": [
            {"order": i, "text": t, "event_seq": i, "config_version": 1}
            for i, t in enumerate(texts)
        ],
    }


def _transcript(messages: list[dict], interruptions=None, template="host_guest") -> dict:
    return {
        "session_id": "s1",
        "topic": "t",
        "template": template,
        "messages": messages,
        "interruptions": interruptions or [],
    }


@pytest.fixture
def _patch_synthesize(monkeypatch):
    """Patch the module-level synthesize_segment reference used by the orchestrator."""
    import app.tts.synthesizer as synth_mod

    def _install(fake: _FakeMimo):
        monkeypatch.setattr(synth_mod, "_mimo_synthesize", fake)

    return _install


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_two_messages_four_segments_monotonic_order(_patch_synthesize) -> None:
    fake = _FakeMimo()
    _patch_synthesize(fake)
    transcript = _transcript(
        [_msg("m1", "host", "主持人", ["你好。", "今天聊什么？"]),
         _msg("m2", "guest", "嘉宾", ["很高兴来。", "聊聊AI吧。"])]
    )
    report = await synthesize_transcript(transcript)
    assert isinstance(report, SynthesisReport)
    assert report.total_segments == 4
    assert [s.order for s in report.segments] == [0, 1, 2, 3]
    # voice/tone resolved correctly per speaker
    assert fake.calls[0][1] == "白桦"  # host
    assert fake.calls[2][1] == "茉莉"  # guest
    assert all(c[2] == "温和、专业的访谈语气，节奏平稳" for c in fake.calls)
    assert report.fallback_count == 0
    assert report.errors == []


@pytest.mark.asyncio
async def test_duration_ms_matches_pydub_decode(_patch_synthesize) -> None:
    fake = _FakeMimo()
    _patch_synthesize(fake)
    transcript = _transcript([_msg("m1", "host", "主持人", ["一句话。"])])
    report = await synthesize_transcript(transcript)
    # 50ms fixture wav → duration within ±50ms tolerance
    assert abs(report.segments[0].duration_ms - 50) <= 50


# ---------------------------------------------------------------------------
# Failure isolation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_single_segment_failure_uses_silence_placeholder(_patch_synthesize) -> None:
    fake = _FakeMimo(fail_indices={1})
    _patch_synthesize(fake)
    transcript = _transcript(
        [_msg("m1", "host", "主持人", ["第一句。", "第二句失败。"]),
         _msg("m2", "guest", "嘉宾", ["第三句。"])]
    )
    report = await synthesize_transcript(transcript)
    assert report.total_segments == 3
    assert report.fallback_count == 1
    assert len(report.errors) == 1
    assert report.errors[0].message_id == "m1"
    assert report.errors[0].seg_order_in_msg == 1
    failed = report.segments[1]
    assert failed.is_silence_fallback is True
    assert failed.audio[:4] == b"RIFF"
    # silence duration ≈ char count * SILENCE_MS_PER_CHAR
    expected = max(300, int(len("第二句失败。") * SILENCE_MS_PER_CHAR))
    assert abs(failed.duration_ms - expected) <= 50
    # other segments unaffected
    assert all(s.is_silence_fallback is False for s in (report.segments[0], report.segments[2]))


@pytest.mark.asyncio
async def test_all_segments_fail_still_returns_report(_patch_synthesize) -> None:
    fake = _FakeMimo(fail_indices={0, 1})
    _patch_synthesize(fake)
    transcript = _transcript([_msg("m1", "host", "主持人", ["甲。", "乙。"])])
    report = await synthesize_transcript(transcript)
    assert report.total_segments == 2
    assert report.fallback_count == 2
    assert len(report.errors) == 2
    assert all(s.is_silence_fallback for s in report.segments)


@pytest.mark.asyncio
async def test_empty_transcript_returns_empty_report(_patch_synthesize) -> None:
    _patch_synthesize(_FakeMimo())
    report = await synthesize_transcript(_transcript([]))
    assert report.total_segments == 0
    assert report.segments == []
    assert report.boundaries == []


# ---------------------------------------------------------------------------
# Interruption boundaries (R5)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_interruption_boundary_targets_last_committed_and_by_first(_patch_synthesize) -> None:
    """m1 (host, interrupted after seg 0) → m2 (guest). Boundary: target=seg0, by=seg1."""
    _patch_synthesize(_FakeMimo())
    transcript = _transcript(
        [_msg("m1", "host", "主持人", ["host 说的话。"]),  # global order 0
         _msg("m2", "guest", "嘉宾", ["guest 插话。"])],  # global order 1
        interruptions=[
            {"id": "i1", "by": "guest", "target": "host", "at_message": "m1", "at_segment": 0}
        ],
    )
    report = await synthesize_transcript(transcript)
    assert len(report.boundaries) == 1
    b = report.boundaries[0]
    assert b.target_global_order == 0
    assert b.by_global_order == 1


@pytest.mark.asyncio
async def test_out_of_range_interruption_skipped_not_raised(_patch_synthesize) -> None:
    _patch_synthesize(_FakeMimo())
    transcript = _transcript(
        [_msg("m1", "host", "主持人", ["甲。"])],
        interruptions=[
            {"id": "iX", "by": "guest", "target": "host", "at_message": "nope", "at_segment": 9}
        ],
    )
    report = await synthesize_transcript(transcript)
    assert report.boundaries == []  # target message has no segments → skipped


# ---------------------------------------------------------------------------
# Concurrency knob (R6)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrency_limit_param_accepted_and_serial_default(_patch_synthesize) -> None:
    fake = _FakeMimo()
    _patch_synthesize(fake)
    transcript = _transcript(
        [_msg("m1", "host", "主持人", ["a。", "b。", "c。"])]
    )
    # serial default
    r1 = await synthesize_transcript(transcript)
    assert r1.total_segments == 3
    # explicit concurrency limit
    fake2 = _FakeMimo()
    _patch_synthesize(fake2)
    r2 = await synthesize_transcript(transcript, concurrency_limit=2)
    assert r2.total_segments == 3
    assert {s.order for s in r2.segments} == {0, 1, 2}
