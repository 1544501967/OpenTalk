"""TTS download MVP package (plan §4 / Revision 2).

Public pipeline:

    transcript dict --synthesize_transcript--> SynthesisReport --mix--> wav bytes

:func:`synthesize_session` glues the two stages and is what the REST job
(``POST /api/tts/{session_id}``) runs in the background.

Submodules:

* :mod:`app.tts.mimo_client` — MiMo TTS (openai SDK), singleton + retries.
* :mod:`app.tts.voice_mapping` — voice / tone presets.
* :mod:`app.tts.synthesizer` — per-segment orchestration (+ silence fallback).
* :mod:`app.tts.mixer` — pydub overlap mixing.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.tts.mixer import MixResult, mix_async
from app.tts.synthesizer import (
    SynthesisReport,
    SynthesizedSegment,
    synthesize_transcript,
)

logger = logging.getLogger("opentalk.tts")


async def synthesize_session(
    transcript: dict[str, Any],
    *,
    client: Any = None,
    concurrency_limit: int | None = None,
) -> tuple[bytes, SynthesisReport]:
    """Run the full TTS pipeline on ``transcript`` → ``(wav_bytes, report)``.

    Stage 1 (:func:`synthesize_transcript`) is async I/O (MiMo calls). Stage 2
    (:func:`mix_async`) is CPU-bound pydub work, run off the event loop via
    ``asyncio.to_thread`` so a long mix never starves ``/health`` etc.
    """
    report = await synthesize_transcript(
        transcript, client=client, concurrency_limit=concurrency_limit
    )
    result: MixResult = await mix_async(report)
    logger.info(
        "synthesize_session done: segments=%d fallback=%d duration_ms=%d truncated=%s",
        report.total_segments,
        report.fallback_count,
        result.duration_ms,
        result.truncated,
    )
    return result.wav, report


__all__ = [
    "synthesize_session",
    "synthesize_transcript",
    "SynthesisReport",
    "SynthesizedSegment",
    "MixResult",
]
