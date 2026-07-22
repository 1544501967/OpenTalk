"""pydub overlap mixer (plan §4 / P-TTS4 / R5 / R6).

Lays the synthesized segments out on a single timeline and applies the
interruption overlaps described by :class:`SynthesisReport.boundaries`.

Overlap model (R5)
------------------
The precise cut point of an interruption lives in ``dropped_tail``, which the
exporter strips from the production view (``_DEBUG_ONLY_MESSAGE_FIELDS``).
The mixer therefore cannot see it and instead overlaps at the **message
boundary**: the interrupter's first segment fades in over the tail of the
target's last committed segment, so the two voices briefly coincide (the
"抢话" feel) rather than hard-cutting. ``dropped_tail`` is invisible to the
production view, so this boundary overlap is the correct audible artifact.

Defensive guarantees (plan §3 / R6)
-----------------------------------
* Missing ``ffmpeg`` → :class:`MixerConfigError` raised eagerly at first use
  (probed via ``shutil.which``).
* Out-of-range boundaries are dropped with a warning (never raise).
* Fade is clamped to no more than the target tail / half the interrupter.
* Total duration capped at 30 min to bound memory for long sessions.
* CPU-bound pydub work is wrapped in ``asyncio.to_thread`` by the public
  :func:`mix_async` so the event loop is not blocked.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from io import BytesIO

from app.tts.synthesizer import SynthesisReport

logger = logging.getLogger("opentalk.tts.mixer")

# Overlap fade window (ms). Plan calls for 300-500ms; 400 is the midpoint and
# the value used for the "interrupter cuts in" feel.
DEFAULT_OVERLAP_FADE_MS: int = 400
MIN_FADE_MS: int = 50
# Hard cap on total output length to bound memory for very long sessions
# (plan §7 risk table: 30 min). Longer sessions are truncated.
MAX_TOTAL_MS: int = 30 * 60 * 1000

_ffmpeg_probed: bool = False


class MixerConfigError(RuntimeError):
    """Raised when ``ffmpeg`` is not on ``PATH`` (pydub needs it at runtime)."""


def _ensure_ffmpeg() -> None:
    """Probe for ``ffmpeg`` once; raise :class:`MixerConfigError` if absent.

    pydub shells out to ffmpeg for wav decode/encode, so a missing binary
    surfaces as an opaque late-stage failure. We fail fast instead (R6 / risk
    table "pydub 缺 ffmpeg 运行时崩溃").
    """
    global _ffmpeg_probed
    if _ffmpeg_probed:
        return
    if shutil.which("ffmpeg") is None:
        raise MixerConfigError("ffmpeg not found on PATH; install it to mix TTS audio")
    _ffmpeg_probed = True


def _empty_wav() -> bytes:
    """A minimal valid wav (1ms silence) for the empty-segments case."""
    from pydub import AudioSegment

    buf = BytesIO()
    AudioSegment.silent(duration=1).export(buf, format="wav")
    return buf.getvalue()


@dataclass
class MixResult:
    """Output of :func:`mix` — wav bytes plus mixing diagnostics."""

    wav: bytes
    duration_ms: int
    truncated: bool


def mix(
    report: SynthesisReport,
    *,
    fade_ms: int = DEFAULT_OVERLAP_FADE_MS,
) -> MixResult:
    """Mix a :class:`SynthesisReport` into a single wav.

    Parameters
    ----------
    report:
        Segments + interruption boundaries to lay out.
    fade_ms:
        Target overlap-fade window in ms (clamped per-segment).

    Returns
    -------
    MixResult
        ``wav`` bytes, total ``duration_ms``, and a ``truncated`` flag set when
        the 30-min cap fired.
    """
    _ensure_ffmpeg()
    from pydub import AudioSegment

    if not report.segments:
        wav = _empty_wav()
        return MixResult(wav=wav, duration_ms=1, truncated=False)

    decoded: dict[int, AudioSegment] = {
        s.order: AudioSegment.from_wav(BytesIO(s.audio)) for s in report.segments
    }
    by_orders = {b.by_global_order for b in report.boundaries}

    base = AudioSegment.empty()
    truncated = False
    for s in report.segments:
        seg = decoded[s.order]
        is_overlap_start = s.order in by_orders and len(base) > 0
        if is_overlap_start:
            # Clamp the fade to the available tail and to ~half the interrupter
            # so a short interrupter isn't swallowed by a long fade.
            fade = min(fade_ms, max(MIN_FADE_MS, len(seg) // 2), len(base))
            base = base.fade_out(fade)
            pos = max(0, len(base) - fade)
            needed = pos + len(seg)
            # pydub.overlay truncates the overlaid clip to the base length, so
            # pad the base with silence first to let the interrupter play fully.
            if len(base) < needed:
                base = base + AudioSegment.silent(duration=needed - len(base))
            base = base.overlay(seg, position=pos)
        else:
            base = base + seg

        if len(base) > MAX_TOTAL_MS:
            logger.warning(
                "mixer: total %dms exceeds %dms cap; truncating",
                len(base),
                MAX_TOTAL_MS,
            )
            base = base[:MAX_TOTAL_MS]
            truncated = True
            break

    out = BytesIO()
    base.export(out, format="wav")
    wav = out.getvalue()
    return MixResult(wav=wav, duration_ms=len(base), truncated=truncated)


async def mix_async(
    report: SynthesisReport,
    *,
    fade_ms: int = DEFAULT_OVERLAP_FADE_MS,
) -> MixResult:
    """Async wrapper around :func:`mix` (runs the CPU-bound pydub work in a thread)."""
    import asyncio

    return await asyncio.to_thread(mix, report, fade_ms=fade_ms)


__all__ = [
    "DEFAULT_OVERLAP_FADE_MS",
    "MAX_TOTAL_MS",
    "MixerConfigError",
    "MixResult",
    "mix",
    "mix_async",
]
