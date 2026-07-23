"""TTS timeline persistence — segment time-axis for video subtitle alignment.

The synthesizer computes each segment's ``duration_ms``
(:class:`app.tts.synthesizer.SynthesisReport.segments`) but the TTS job
historically discarded it (only the wav + ``fallback_count`` were kept). This
module persists the per-segment timeline to ``transcripts/{id}.tts.json`` so
the video renderer can align subtitles to the audio precisely (the transcript
JSON only carries ``event_seq`` order, not real time).

Pure functions over :class:`SynthesisReport` — the only IO is
:func:`write_timeline`'s atomic write.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from app.tts.synthesizer import SynthesisReport
from app.transcript.editor import _atomic_write_json


def build_timeline(report: SynthesisReport) -> list[dict[str, Any]]:
    """Return per-segment timeline dicts with cumulative ``start_ms``/``end_ms``.

    Segments are processed in ``report.segments`` order (already sorted by the
    synthesizer on global ``order``). Each entry carries ``text`` / ``speaker``
    / ``role`` + the cumulative time window derived from ``duration_ms``. The
    ``audio`` bytes are deliberately NOT included (not JSON-persistable).
    """
    timeline: list[dict[str, Any]] = []
    cursor_ms = 0
    for seg in report.segments:
        duration_ms = int(seg.duration_ms or 0)
        timeline.append(
            {
                "order": seg.order,
                "message_id": seg.message_id,
                "speaker": seg.speaker,
                "role": seg.role,
                "text": seg.text,
                "start_ms": cursor_ms,
                "end_ms": cursor_ms + duration_ms,
                "duration_ms": duration_ms,
                "is_silence_fallback": seg.is_silence_fallback,
            }
        )
        cursor_ms += duration_ms
    return timeline


def write_timeline(
    report: SynthesisReport, session_id: str, out_dir: str | Path
) -> Path:
    """Atomically write the timeline to ``out_dir/{session_id}.tts.json``.

    Returns the written path. Shape:
    ``{session_id, total_duration_ms, segment_count, segments: [...]}``.
    """
    out_root = Path(out_dir)
    timeline = build_timeline(report)
    total_ms = timeline[-1]["end_ms"] if timeline else 0
    payload = {
        "session_id": session_id,
        "total_duration_ms": total_ms,
        "segment_count": len(timeline),
        "segments": timeline,
    }
    out_path = out_root / f"{session_id}.tts.json"
    _atomic_write_json(out_path, payload)
    return out_path


__all__ = ["build_timeline", "write_timeline"]
