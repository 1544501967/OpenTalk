"""Per-segment synthesis orchestration (plan §4 / P-TTS2 / R5 / R6).

Walks a transcript dict (the production JSON written by the exporter) and
synthesizes one wav per ``MsgSegment``, producing a :class:`SynthesisReport`
ready for the mixer. Responsibilities:

* Iterate ``messages[].segments[]`` in order, assigning a **global monotonic
  order** to each synthesized segment (the mixer relies on this to lay audio
  out on a single timeline).
* Resolve voice / tone per segment via :mod:`app.tts.voice_mapping`.
* Isolate failures: a single MiMo error degrades that segment to a silence
  placeholder (duration estimated from the text length) so the downstream
  timeline never collapses (plan §3 "失败不爆炸").
* Compute :class:`InterruptionBoundary` pairs (target's last committed segment
  ↔ interrupter's first segment) so the mixer can apply message-boundary
  overlaps (R5: the precise cut point lives in ``dropped_tail`` which is
  stripped from the production view, so we overlap at the committed boundary).

Concurrency: default **serial** (MiMo rate limits / billing are unknown). A
``concurrency_limit`` knob is wired through the signature (R6) but defaults to
``None`` (serial) — left for later enablement once load data exists.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass, field
from io import BytesIO
from typing import Any, Optional

from app.tts.mimo_client import synthesize_segment as _mimo_synthesize
from app.tts.voice_mapping import resolve_tone, resolve_voice

logger = logging.getLogger("opentalk.tts.synthesizer")

# Duration estimate for a silence placeholder when real synthesis fails.
# ~200ms per Chinese character keeps the timeline roughly proportional.
SILENCE_MS_PER_CHAR: float = 200.0
SILENCE_MIN_MS: int = 300


# ---------------------------------------------------------------------------
# Data shapes
# ---------------------------------------------------------------------------


@dataclass
class SynthesizedSegment:
    """One synthesized (or silence-placeholder) segment on the global timeline."""

    order: int
    message_id: str
    seg_order_in_msg: int
    speaker: str
    role: str
    text: str
    audio: bytes
    duration_ms: int
    is_silence_fallback: bool = False


@dataclass
class SynthesisError:
    """Record of one failed segment (kept out of the audio path)."""

    message_id: str
    seg_order_in_msg: int
    speaker: str
    text: str
    error: str


@dataclass
class InterruptionBoundary:
    """A message-boundary overlap point (R5).

    ``target_global_order`` is the global order of the interrupted speaker's
    last *committed* segment; ``by_global_order`` is the global order of the
    interrupter's first segment. The mixer fades the target tail and overlays
    the interrupter so the two voices briefly coincide.
    """

    target_global_order: int
    by_global_order: int


@dataclass
class SynthesisReport:
    segments: list[SynthesizedSegment] = field(default_factory=list)
    errors: list[SynthesisError] = field(default_factory=list)
    boundaries: list[InterruptionBoundary] = field(default_factory=list)
    total_segments: int = 0
    fallback_count: int = 0


# ---------------------------------------------------------------------------
# pydub helpers (run off the event loop via asyncio.to_thread)
# ---------------------------------------------------------------------------


def _wav_duration_ms(audio: bytes) -> int:
    """Decode wav bytes with pydub and return duration in ms (whole ms)."""
    from pydub import AudioSegment

    seg = AudioSegment.from_wav(BytesIO(audio))
    return int(seg.duration_seconds * 1000)


def _silence_wav(duration_ms: int) -> bytes:
    """Render ``duration_ms`` of silence as wav bytes."""
    from pydub import AudioSegment

    seg = AudioSegment.silent(duration=max(1, duration_ms))
    buf = BytesIO()
    seg.export(buf, format="wav")
    return buf.getvalue()


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


def _estimate_silence_ms(text: str) -> int:
    """Char-count fallback duration for a failed segment."""
    return max(SILENCE_MIN_MS, int(len(text) * SILENCE_MS_PER_CHAR))


async def synthesize_transcript(
    transcript: dict[str, Any],
    *,
    client: Any = None,
    concurrency_limit: Optional[int] = None,
) -> SynthesisReport:
    """Synthesize every segment in ``transcript`` into a :class:`SynthesisReport`.

    Parameters
    ----------
    transcript:
        The production transcript dict (``messages[]`` / ``interruptions[]`` /
        ``template``).
    client:
        Optional MiMo client for test injection (forwarded to
        :func:`synthesize_segment`).
    concurrency_limit:
        ``None`` or ``<=1`` → serial (default, safest given unknown MiMo rate
        limits). ``>1`` → bounded concurrent synthesis via a semaphore.
    """
    template = transcript.get("template") or "host_guest"
    messages = transcript.get("messages") or []
    interruptions = transcript.get("interruptions") or []

    tone = resolve_tone(template)

    # Build the flat work list + a per-message global-order index. Skip empty
    # segments so they don't consume a MiMo call or a timeline slot.
    tasks: list[dict[str, Any]] = []
    msg_global_orders: dict[str, list[int]] = {}
    msg_speaker: dict[str, str] = {}
    msg_order: list[str] = []
    global_order = 0
    for msg in messages:
        mid = msg.get("id")
        if mid is None:
            continue
        msg_order.append(mid)
        speaker = msg.get("speaker", "") or ""
        role = msg.get("role", "") or speaker
        msg_speaker[mid] = speaker
        msg_global_orders[mid] = []
        voice = resolve_voice(speaker, template)
        for seg in msg.get("segments") or []:
            text = (seg.get("text") or "").strip()
            if not text:
                continue
            seg_order = seg.get("order", len(msg_global_orders[mid]))
            tasks.append(
                {
                    "order": global_order,
                    "message_id": mid,
                    "seg_order_in_msg": seg_order,
                    "speaker": speaker,
                    "role": role,
                    "text": text,
                    "voice": voice,
                    "tone": tone,
                }
            )
            msg_global_orders[mid].append(global_order)
            global_order += 1

    errors: list[SynthesisError] = []

    async def _do_one(t: dict[str, Any]) -> SynthesizedSegment:
        try:
            audio = await _mimo_synthesize(
                t["text"], t["voice"], t["tone"], client=client
            )
            duration_ms = await asyncio.to_thread(_wav_duration_ms, audio)
            return SynthesizedSegment(
                order=t["order"],
                message_id=t["message_id"],
                seg_order_in_msg=t["seg_order_in_msg"],
                speaker=t["speaker"],
                role=t["role"],
                text=t["text"],
                audio=audio,
                duration_ms=duration_ms,
                is_silence_fallback=False,
            )
        except Exception as exc:
            # Isolate failure: silence placeholder keeps the timeline intact.
            logger.warning(
                "synthesis failed for %s seg %s: %s; using silence placeholder",
                t["message_id"],
                t["seg_order_in_msg"],
                exc,
            )
            errors.append(
                SynthesisError(
                    message_id=t["message_id"],
                    seg_order_in_msg=t["seg_order_in_msg"],
                    speaker=t["speaker"],
                    text=t["text"],
                    error=f"{type(exc).__name__}: {exc}",
                )
            )
            duration_ms = _estimate_silence_ms(t["text"])
            audio = await asyncio.to_thread(_silence_wav, duration_ms)
            return SynthesizedSegment(
                order=t["order"],
                message_id=t["message_id"],
                seg_order_in_msg=t["seg_order_in_msg"],
                speaker=t["speaker"],
                role=t["role"],
                text=t["text"],
                audio=audio,
                duration_ms=duration_ms,
                is_silence_fallback=True,
            )

    if concurrency_limit and concurrency_limit > 1:
        sem = asyncio.Semaphore(concurrency_limit)

        async def _bounded(t: dict[str, Any]) -> SynthesizedSegment:
            async with sem:
                return await _do_one(t)

        results = await asyncio.gather(*[_bounded(t) for t in tasks])
    else:
        results = [await _do_one(t) for t in tasks]

    segments = sorted(results, key=lambda s: s.order)
    fallback_count = sum(1 for s in segments if s.is_silence_fallback)
    boundaries = _compute_boundaries(
        interruptions, msg_order, msg_speaker, msg_global_orders, len(segments)
    )

    return SynthesisReport(
        segments=segments,
        errors=errors,
        boundaries=boundaries,
        total_segments=len(segments),
        fallback_count=fallback_count,
    )


def _compute_boundaries(
    interruptions: list[dict[str, Any]],
    msg_order: list[str],
    msg_speaker: dict[str, str],
    msg_global_orders: dict[str, list[int]],
    total_segments: int,
) -> list[InterruptionBoundary]:
    """Map each interruption to a (target_last, by_first) global-order pair.

    Per R5 we overlap at the **message boundary**: the target's last committed
    segment (last entry of its ``msg_global_orders``) and the interrupter's
    first segment (first segment of the next message whose speaker matches
    ``by``). Out-of-range / unresolvable interruptions are logged and skipped
    rather than raising (plan §3 graceful degradation).
    """
    boundaries: list[InterruptionBoundary] = []
    for intr in interruptions:
        intr_id = intr.get("id", "?")
        at_message = intr.get("at_message")
        by = intr.get("by")
        target_globals = msg_global_orders.get(at_message) or []
        if not target_globals:
            logger.warning(
                "interruption %s: target message %r has no segments; skipping",
                intr_id,
                at_message,
            )
            continue
        target_last = target_globals[-1]

        by_first: Optional[int] = None
        try:
            start_idx = msg_order.index(at_message) + 1
        except ValueError:
            start_idx = 0
        for next_mid in msg_order[start_idx:]:
            if msg_speaker.get(next_mid) == by:
                gl = msg_global_orders.get(next_mid) or []
                if gl:
                    by_first = gl[0]
                    break
        if by_first is None:
            # Fall back to the immediately following global order, if valid.
            if target_last + 1 < total_segments:
                by_first = target_last + 1
            else:
                logger.warning(
                    "interruption %s: no interrupter segment found; skipping",
                    intr_id,
                )
                continue
        boundaries.append(
            InterruptionBoundary(
                target_global_order=target_last, by_global_order=by_first
            )
        )
    return boundaries


__all__ = [
    "SILENCE_MS_PER_CHAR",
    "SynthesizedSegment",
    "SynthesisError",
    "InterruptionBoundary",
    "SynthesisReport",
    "synthesize_transcript",
]
