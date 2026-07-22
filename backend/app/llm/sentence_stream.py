"""Streaming sentence segmentation for LLM output.

Plan reference: §4.1, §5 P1.2.

``split_into_sentences`` consumes a raw LLM token stream (async iterator of
``str`` deltas) and yields :class:`Segment` objects whose ``text`` is one
sentence-ish span. The function is deliberately small — later phases extend
``Segment`` with ``order`` / ``is_candidate_point`` etc. (see plan §4.4); we
keep only what sentence segmentation needs today.

Three emit triggers, in evaluation order:

1. **Terminator punctuation** — ``[。！？；!?;\\n]`` ends a sentence immediately
   (terminator included in the emitted text).
2. **Max-length fallback** — when ``len(buffer) > max_len`` (default 80) and no
   terminator has arrived, cut at the most recent secondary splitter
   (``[，,]`` or space); if no splitter exists, hard-cut at ``max_len``. The
   emitted :class:`Segment` carries ``forced_split=True``.
3. **Idle fallback** — when the gap between two adjacent tokens exceeds
   ``idle_threshold_ms`` (default 300) and the buffer is non-empty, flush the
   buffer so the front-end is not starved while the LLM is thinking. The
   emitted segment keeps ``forced_split=False`` (the boundary is time-driven,
   not a real sentence boundary).

At normal stream end any residual non-empty buffer is flushed as a final
segment.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import AsyncIterator, Callable, Optional


# Terminators that always close a sentence (included in the emitted text).
#
# Plan §5 P1.2 lists the character class ``[。！？；!?;\\n]``; we additionally
# include the ASCII period ``.`` because the same plan's test-category list
# ("纯英文 .?!", plan §5 P1.2) explicitly groups ``.`` as the English
# terminator — without it, ordinary English sentences would never split.
TERMINATORS: frozenset[str] = frozenset("。！？；.!?;\n")

# Secondary splitters consulted by the max-length fallback.
_SECONDARY_SPLITTERS: frozenset[str] = frozenset("，, ")

# A "soft minimum" so the max-length fallback does not cut absurdly early when
# the only splitter in the buffer is at position 0-2. We require the cut to
# produce a segment of at least ``max_len // 2`` chars; otherwise we hard-cut.
_HALF_MAX = 0.5


@dataclass
class Segment:
    """One emitted span from the sentence stream.

    Later phases extend this with ``order``, ``is_candidate_point`` etc.
    (plan §4.4). For P1.2 we carry only the text and a forced-split flag.
    """

    text: str
    forced_split: bool = False


async def split_into_sentences(
    token_iter: AsyncIterator[str],
    *,
    time_fn: Callable[[], float] = time.monotonic,
    idle_threshold_ms: float = 300.0,
    max_len: int = 80,
    min_idle_emit: int = 6,
) -> AsyncIterator[Segment]:
    """Segment an LLM token stream into sentence-ish :class:`Segment` yields.

    Parameters
    ----------
    token_iter:
        Upstream async iterator of text deltas (e.g. ``stream_chat`` output).
        Each delta may be one or more characters.
    time_fn:
        Injectable monotonic clock — tests pass a controllable fake. Defaults
        to :func:`time.monotonic`.
    idle_threshold_ms:
        Maximum tolerable gap (in milliseconds) between two adjacent tokens
        before the buffer is flushed to avoid starving downstream consumers.
    max_len:
        Hard upper bound on buffered characters before the max-length fallback
        kicks in.

    Yields
    ------
    Segment
        One per detected sentence boundary. Pure-whitespace emits are skipped
        so callers never see empty segments.
    """
    buffer = ""
    last_arrival: Optional[float] = None

    async for token in token_iter:
        if not token:
            # SDK occasionally yields empty deltas; skip silently so we don't
            # perturb the idle-gap measurement.
            continue

        now = time_fn()

        # Idle fallback — evaluated *before* appending the new token so the
        # flushed segment ends at the previous token, not mid-new-token.
        #
        # min_idle_emit: only flush on idle if the buffer is long enough.
        # Short buffers (e.g. "但其实呢", "自然") are held so they merge with
        # the next token instead of becoming a standalone fragment. This keeps
        # one speaker's turn cohesive — fewer broken lines in the UI and
        # smoother TTS (no per-fragment synthesis of a lone "？" / "增长").
        if last_arrival is not None and buffer:
            gap_ms = (now - last_arrival) * 1000.0
            if gap_ms > idle_threshold_ms and len(buffer) >= min_idle_emit:
                yield Segment(text=buffer)
                buffer = ""
        last_arrival = now

        buffer += token

        # Terminator scan: a single token may contain multiple terminators
        # (e.g. ``".\n"`` or a markdown list with newlines). Walk char-by-char
        # and emit at each terminator.
        new_buffer = ""
        for ch in buffer:
            new_buffer += ch
            if ch in TERMINATORS:
                if new_buffer.strip():
                    yield Segment(text=new_buffer)
                new_buffer = ""
        buffer = new_buffer

        # Max-length fallback. A single huge token may push the buffer well
        # past ``max_len``, so loop until we're back under the cap.
        while len(buffer) > max_len:
            cut_pos = -1
            # Search the rightmost secondary splitter within the buffer.
            for i in range(len(buffer) - 1, -1, -1):
                if buffer[i] in _SECONDARY_SPLITTERS:
                    cut_pos = i
                    break

            min_acceptable = int(max_len * _HALF_MAX)
            if cut_pos >= min_acceptable:
                emitted = buffer[: cut_pos + 1]
                buffer = buffer[cut_pos + 1 :]
            else:
                # No splitter in the back half → hard-cut at exactly ``max_len``.
                emitted = buffer[:max_len]
                buffer = buffer[max_len:]

            if emitted.strip():
                yield Segment(text=emitted, forced_split=True)

    # End-of-stream flush.
    if buffer.strip():
        yield Segment(text=buffer)
