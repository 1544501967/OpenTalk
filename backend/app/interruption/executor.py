"""Interruption executor: single source of truth for applying an
interruption at a segment boundary (plan §5 P1.5).

Plan §5 P1.5 calls for a small ``executor.py`` that wraps the segment-
boundary atomic teardown sequence so the Dispatcher can delegate to it
instead of inlining the logic. The sequence (order not reorderable,
mirroring plan §5 P1.4) is:

1. ``await agent_iter.aclose()`` — release the speaker's LLM stream per
   the P1.3.1 cancellation contract.
2. ``accumulator.mark_interruption(...)`` — record the :class:`Interruption`
   in the transcript and obtain the WS event.
3. ``await post_event(ws_out_q, intr_evt, ...)`` — hand the event to the
   backpressure WS sender (no direct ``ws.send_json``).
4. ``accumulator.close_turn(interrupted=True, ...)`` — close out the
   current message; dropped_segments / dropped_tail are zero/empty here
   because the segment was already committed to the transcript before
   the verdict arrived (single-event-source invariant, plan §4.4).
5. ``await post_event(ws_out_q, end_evt, ...)`` — flush the
   ``turn_ended`` event.

The Dispatcher's ``_drive_one_turn`` invokes this helper on the
``verdict.interrupt`` branch; behavior is identical to the inlined code
that previously lived there (verified by the existing
``test_path_2_interrupt_triggers_aclose_and_floor_switch`` regression
test in ``tests/test_dispatcher.py``).

The helper is intentionally narrow — it does **not** decide *whether* to
interrupt (that's the Judge task's job) nor advance the floor state
machine (that's the Dispatcher's job). It only performs the teardown.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from app.dispatcher.ws_sender import (
    DEFAULT_OVERLOAD_TIMEOUT,
    post_event,
)
from app.transcript.accumulator import TranscriptAccumulator, WSEvent

logger = logging.getLogger("opentalk.interruption_executor")


async def apply_interruption(
    *,
    agent_iter: Any,
    accumulator: TranscriptAccumulator,
    ws_out_q: asyncio.Queue,
    interrupter_id: str,
    target_id: str,
    at_message: str,
    at_segment: int,
    reason: str,
    rule_matched: str = "",
    judge_raw_output: str = "",
    judge_latency_ms: float = 0.0,
    overload_timeout: float = DEFAULT_OVERLOAD_TIMEOUT,
) -> tuple[WSEvent, WSEvent]:
    """Apply an interruption end-to-end and emit the two resulting WS events.

    Parameters mirror the fields the Dispatcher already had inline; the
    names follow plan §4.5 naming table (``interrupter_id`` corresponds
    to ``interruptions[*].by``; ``target_id`` to ``target``;
    ``at_message`` / ``at_segment`` to the similarly named fields).

    Returns
    -------
    (interruption_event, turn_ended_event)
        The two :class:`WSEvent` objects produced, in emission order.
        The Dispatcher does not currently use the return value — it
        updates ``outcome.end_reason`` itself and returns — but the
        events are returned for testability and forward-compat (e.g. a
        future hook could attach metrics).

    Raises
    ------
    Exception
        Any exception from ``agent_iter.aclose`` /
        ``accumulator.mark_interruption`` / ``post_event`` propagates.
        The Dispatcher's ``_drive_one_turn`` outer try/except converts
        these to ``ERROR`` → ``STOPPING`` → ``STOPPED`` per the state
        machine contract; in particular, ``WSOverload`` from
        :func:`post_event` triggers the ``ws_protocol_error`` path.
    """
    # 1. Release the speaker's iterator (cancellation contract P1.3.1).
    await agent_iter.aclose()

    # 2. Record the Interruption + emit WS event.
    intr_evt = accumulator.mark_interruption(
        by=interrupter_id,
        target=target_id,
        at_message=at_message,
        at_segment=at_segment,
        reason=reason,
        rule_matched=rule_matched,
        judge_raw_output=judge_raw_output,
        judge_latency_ms=judge_latency_ms,
    )
    await post_event(ws_out_q, intr_evt, overload_timeout=overload_timeout)

    # 3. Close the turn (interrupted=True). dropped_segments / dropped_tail
    #    are zero / empty: by the time the verdict arrives, the segment
    #    was already committed to the transcript (single-event-source
    #    invariant, plan §4.4). The "dropped" semantic belongs to in-flight
    #    segments that never made it to append_and_emit — out of scope for
    #    the MVP teardown sequence.
    end_evt = accumulator.close_turn(
        target_id,
        interrupted=True,
        interrupted_after_segment=at_segment,
        dropped_segments=0,
        dropped_tail="",
    )
    await post_event(ws_out_q, end_evt, overload_timeout=overload_timeout)

    return (intr_evt, end_evt)


__all__ = ["apply_interruption"]
