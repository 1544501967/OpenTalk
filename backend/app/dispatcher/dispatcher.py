"""Dispatcher: drives a session through the floor-state machine and brokers
the segment-boundary atomic sequence (plan §4.2, §4.4, §5 P1.4).

The Dispatcher is the single conductor of a live session. It:

* pulls :class:`~app.llm.sentence_stream.Segment` objects from each
  :class:`~app.agents.agent.Agent` in turn;
* at every segment boundary runs the **atomic sequence** (order not
  reorderable — plan §5 P1.4):

  1. ``accumulator.append_and_emit(seg, ...)`` — persist to transcript and
     allocate the next ``event_seq`` (single event source).
  2. ``await post_event(ws_out_q, event)`` — hand off to the backpressure
     WS sender task. Dispatcher never calls ``ws.send_json`` directly.
  3. ``await judge_in_q.put(candidate)`` then
     ``await wait_for(judge_out_q.get(), timeout=judge_timeout)`` — Judge
     gets the candidate; verdict drives the interruption decision.

* enforces :class:`~app.config.InterruptConfig` limits
  (``min_turn_sentences`` / ``max_monologue_sentences`` / ``max_turns``);
* owns the per-iteration ``try/finally`` that runs
  ``await agent_iter.aclose()`` (plan P1.3.1 cancellation contract) and
  the outermost session-level ``try/finally`` that always exports a
  transcript — full on success, partial on failure.

Judge integration
-----------------
This module defines the :class:`JudgeCandidate` / :class:`JudgeVerdict`
contracts and consumes them via the two queues the caller (main.py)
creates. P1.4 ships with a mock judge task; P1.5 swaps in the real
``judge_task`` without touching Dispatcher code.

Single-event-source invariant (plan §4.4)
-----------------------------------------
The Dispatcher never constructs sentence / turn_started / turn_ended /
interruption / session_started / session_ended events itself — they all
come from :class:`~app.transcript.accumulator.TranscriptAccumulator`
return values. The only WSEvent the Dispatcher builds directly is the
``error`` event (the accumulator has no ``emit_error`` method by design;
errors are exceptional).
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from app.agents.agent import Agent, DialogueContext
from app.config import InterruptConfig
from app.dispatcher.state_machine import FloorEvent, FloorState, transition
from app.dispatcher.ws_sender import (
    DEFAULT_OVERLOAD_TIMEOUT,
    WSOverload,
    post_event,
)
from app.interruption.executor import apply_interruption
from app.interruption.rule_candidates import is_candidate
from app.llm.sentence_stream import Segment
from app.transcript.accumulator import (
    TranscriptAccumulator,
    WSEvent,
    agent_records_from_agents,
)
from app.transcript.exporter import export as export_transcript

logger = logging.getLogger("opentalk.dispatcher")

# How long to wait for a Judge verdict before falling back to "no interrupt".
# Plan P1.5 set 1.5s; raised to 5.0 after real testing — glm-4-flash judge
# calls (network + JSON gen) routinely exceed 1.5s, which made every judge
# time out and suppressed all interruptions. Overridable per-call for tests.
DEFAULT_JUDGE_TIMEOUT: float = 5.0

# Default cap on total turns (each turn = one speaker's monologue). Plan
# §5 P1.4 acceptance mentions "5 turn" end-to-end; we default to 4 so a
# full A-B-A-B fits and tests can override.
DEFAULT_MAX_TURNS: int = 10  # was 4 — too short for interviews (ended right after a breakoff); 10 ≈ 5 round-trips


# ---------------------------------------------------------------------------
# Judge contract (shared with P1.5 judge_task — keep stable)
# ---------------------------------------------------------------------------


@dataclass
class JudgeCandidate:
    """Dispatcher → Judge task payload (plan §5 P1.5 双队列架构).

    The ``candidate_id`` correlates a :class:`JudgeVerdict` back to its
    originating segment, so P1.5 can pipeline candidates without the
    Dispatcher restructuring.
    """

    candidate_id: str
    session_id: str
    speaker: str
    segment_text: str
    segment_order: int
    message_id: str
    is_candidate_point: bool
    config_version: int
    enqueued_at: float = field(default_factory=time.monotonic)
    # Free-form context bag for the Judge: opposing speaker's id/role,
    # interrupt_tendency values, recent history summary. Kept loose so
    # P1.5 can extend without breaking the dataclass.
    context: dict[str, Any] = field(default_factory=dict)


@dataclass
class JudgeVerdict:
    """Judge task → Dispatcher payload."""

    candidate_id: str
    interrupt: bool = False
    reason: str = ""
    rule_matched: str = ""
    judge_raw_output: str = ""
    judge_latency_ms: float = 0.0


# ---------------------------------------------------------------------------
# Internal per-turn outcome
# ---------------------------------------------------------------------------


@dataclass
class _TurnOutcome:
    """Why the inner ``async for`` exited for one speaker.

    ``error_*`` fields are populated only when ``end_reason == "error"``.
    """

    end_reason: str  # "natural" | "interrupted" | "max_monologue" | "error"
    sentence_count: int = 0
    last_segment_order: int = -1
    error_code: str = ""
    error_message: str = ""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_session_id() -> str:
    """Generate a filesystem-safe session id (used for transcript path)."""
    # uuid4 hex is 32 chars, all hex (matches main.py's session_id regex).
    return uuid.uuid4().hex


def _build_error_event(code: str, message: str) -> WSEvent:
    """Build an ``error`` WSEvent.

    The accumulator is the single source for every *protocol* event, but
    error frames are exceptional and the Dispatcher owns them — the
    accumulator has no ``emit_error`` method by design (plan §4.4).
    """
    return WSEvent(type="error", code=code, message=message)


# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------


async def run_session(
    ws: Any,
    ws_out_q: asyncio.Queue,
    accumulator: TranscriptAccumulator,
    agents: list[Agent],
    *,
    topic: str,
    template: str,
    config: InterruptConfig,
    judge_in_q: asyncio.Queue,
    judge_out_q: asyncio.Queue,
    session_id: Optional[str] = None,
    out_dir: str | Path = "transcripts",
    max_turns: int = DEFAULT_MAX_TURNS,
    judge_timeout: float = DEFAULT_JUDGE_TIMEOUT,
    overload_timeout: float = DEFAULT_OVERLOAD_TIMEOUT,
    stop_event: Optional[asyncio.Event] = None,
) -> None:
    """Drive one full session end-to-end.

    Parameters
    ----------
    ws:
        WebSocket-like object (used only for ``send_json`` by the
        ws_sender task — this function does not call ``ws`` directly).
    ws_out_q:
        Bounded queue between the Dispatcher and the ws_sender task.
        ``maxsize=100`` per plan §5 P1.4. The Dispatcher enqueues a
        ``None`` sentinel on exit so the sender drains and stops.
    accumulator:
        The session's :class:`TranscriptAccumulator`. Must be freshly
        constructed (no prior ``start_session`` call).
    agents:
        Exactly two :class:`Agent` instances — agent A and agent B.
        ``agents[0]`` speaks first (FloorState.A_SPEAKING).
    topic, template, config:
        Forwarded to :meth:`TranscriptAccumulator.start_session`.
    judge_in_q, judge_out_q:
        Queues shared with the Judge task (mock in P1.4, real in P1.5).
    session_id:
        Optional override; otherwise generated via :func:`_make_session_id`.
    out_dir:
        Transcript export directory. Passed to
        :func:`app.transcript.exporter.export`.
    max_turns:
        Hard cap on turn count. Each turn = one speaker's monologue.
    judge_timeout:
        Per-candidate Judge wait. Plan P1.5 default 1.5s.
    overload_timeout:
        Passed through to :func:`post_event` (5s default per plan §5 P1.4).
    stop_event:
        Optional :class:`asyncio.Event` set by the WS route when the
        client sends ``stop_session``. Checked between segments so a
        graceful stop honors in-flight Judge waits.

    Lifecycle
    ---------
    On any exit path (normal, error, exception) the outermost ``finally``
    exports the transcript. On error paths an ``error`` WSEvent is
    enqueued before export so the client sees why the session ended.
    """
    if len(agents) != 2:
        raise ValueError(f"run_session expects exactly 2 agents, got {len(agents)}")

    sid = session_id or _make_session_id()
    agent_a, agent_b = agents
    speakers: list[Agent] = [agent_a, agent_b]

    state: FloorState = FloorState.IDLE
    history: list[dict[str, str]] = []
    error_info: tuple[str, str] | None = None
    turn_open: bool = False
    current_agent: Optional[Agent] = None

    # Pre-open the session via accumulator so the session_started event
    # is the first thing the client sees.
    try:
        session_started = accumulator.start_session(
            session_id=sid,
            topic=topic,
            template=template,
            config=config,
            agents=agent_records_from_agents(speakers),
        )
        await post_event(ws_out_q, session_started, overload_timeout=overload_timeout)
        state = transition(state, FloorEvent.START_SESSION)  # IDLE → A_SPEAKING
    except Exception as exc:
        logger.exception("start_session failed: %s", exc)
        error_info = ("internal_error", f"start_session failed: {exc}")
        try:
            state = transition(state, FloorEvent.ERROR)
        except Exception:
            pass
        await _finalize_and_export(
            accumulator=accumulator,
            ws_out_q=ws_out_q,
            out_dir=out_dir,
            state=state,
            error_info=error_info,
            overload_timeout=overload_timeout,
            turn_open=False,
            last_speaker=None,
        )
        return

    try:
        # Main turn loop. Each iteration drives one speaker's monologue.
        turn_idx = 0
        while turn_idx < max_turns:
            # Honor graceful stop between turns.
            if stop_event is not None and stop_event.is_set():
                state = transition(state, FloorEvent.STOP)
                break

            current_agent = speakers[turn_idx % 2]
            other_agent = speakers[(turn_idx + 1) % 2]

            # Open the turn — accumulator is the event source.
            turn_started = accumulator.start_turn(current_agent.id, current_agent.id)
            # Use the agent's *role* (e.g. "主持人") as the on-wire role.
            turn_started.role = current_agent.role
            turn_started.extra["role"] = current_agent.role
            await post_event(ws_out_q, turn_started, overload_timeout=overload_timeout)
            turn_open = True
            current_msg_id = turn_started.extra.get("message_id", f"m{turn_idx + 1}")

            ctx = DialogueContext(
                topic=topic,
                history=list(history),
                config=config,
            )

            outcome = await _drive_one_turn(
                current_agent=current_agent,
                other_agent=other_agent,
                ctx=ctx,
                accumulator=accumulator,
                ws_out_q=ws_out_q,
                judge_in_q=judge_in_q,
                judge_out_q=judge_out_q,
                config=config,
                current_msg_id=current_msg_id,
                session_id=sid,
                judge_timeout=judge_timeout,
                overload_timeout=overload_timeout,
                stop_event=stop_event,
            )
            turn_open = False  # _drive_one_turn always closes the turn (or errors)

            if outcome.end_reason == "error":
                error_info = (outcome.error_code, outcome.error_message)
                state = transition(state, FloorEvent.ERROR)
                break

            # Update dialogue history with this turn's full text so the
            # next speaker's system prompt can reference it.
            try:
                msg = accumulator.get_transcript().messages[-1]
                history.append(
                    {
                        "speaker": current_agent.id,
                        "role": current_agent.role,
                        "text": msg.content,
                    }
                )
            except Exception:  # defensive — history is best-effort
                logger.warning("could not read last message for history")

            # State transitions.
            if outcome.end_reason == "interrupted":
                state = transition(state, FloorEvent.JUDGE_YES_INTERRUPT)
            elif outcome.end_reason == "max_monologue":
                state = transition(state, FloorEvent.MAX_MONOLOGUE_HIT)
            else:  # natural
                state = transition(state, FloorEvent.AGENT_NATURAL_END)

            turn_idx += 1
            # If next iteration would exceed max_turns, flag STOPPING now.
            if turn_idx >= max_turns:
                state = transition(state, FloorEvent.MAX_TURNS_HIT)
                break

        # Graceful completion path: ERROR → handled above; otherwise
        # move IDLE/A/B → STOPPING via STOP, then to STOPPED via finalize.
        if state is not FloorState.ERROR and state is not FloorState.STOPPING:
            try:
                state = transition(state, FloorEvent.STOP)
            except Exception:
                # Already terminal-ish; ignore — finally handles export.
                pass

        await _finalize_and_export(
            accumulator=accumulator,
            ws_out_q=ws_out_q,
            out_dir=out_dir,
            state=state,
            error_info=error_info,
            overload_timeout=overload_timeout,
            turn_open=turn_open,
            last_speaker=current_agent,
        )
    except Exception as exc:
        # Catastrophic fallback — outermost catch-all.
        logger.exception("dispatcher fatal: %s", exc)
        error_info = ("internal_error", f"unexpected: {type(exc).__name__}: {exc}")
        try:
            state = transition(state, FloorEvent.ERROR)
        except Exception:
            pass
        await _finalize_and_export(
            accumulator=accumulator,
            ws_out_q=ws_out_q,
            out_dir=out_dir,
            state=state,
            error_info=error_info,
            overload_timeout=overload_timeout,
            turn_open=turn_open,
            last_speaker=current_agent,
        )


# ---------------------------------------------------------------------------
# Per-turn driver
# ---------------------------------------------------------------------------


async def _drive_one_turn(
    *,
    current_agent: Agent,
    other_agent: Agent,
    ctx: DialogueContext,
    accumulator: TranscriptAccumulator,
    ws_out_q: asyncio.Queue,
    judge_in_q: asyncio.Queue,
    judge_out_q: asyncio.Queue,
    config: InterruptConfig,
    current_msg_id: str,
    session_id: str,
    judge_timeout: float,
    overload_timeout: float,
    stop_event: Optional[asyncio.Event],
) -> _TurnOutcome:
    """Stream one speaker's monologue until natural end, interrupt, or error.

    Implements the segment-boundary atomic sequence (plan §5 P1.4) and the
    P1.3.1 cancellation contract (``aclose`` on every exit).

    Always closes the turn via :meth:`close_turn` before returning, except
    on the ``error`` path where the caller's ``_finalize_and_export``
    handles open-turn cleanup defensively.
    """
    outcome = _TurnOutcome(end_reason="natural")
    agent_iter = current_agent.stream_sentences(ctx)
    sentence_count = 0
    # Sliding window of the current speaker's recent segment texts —
    # forwarded to the Judge via candidate.context so the LLM sees "the
    # last 1-3 sentences" without having to re-read the transcript.
    speaker_recent_sentences: list[str] = []

    try:
        async for seg in agent_iter:
            # Honor graceful stop mid-turn.
            if stop_event is not None and stop_event.is_set():
                outcome.end_reason = "natural"
                outcome.sentence_count = sentence_count
                outcome.last_segment_order = sentence_count - 1
                end_evt = accumulator.close_turn(
                    current_agent.id,
                    interrupted=False,
                    interrupted_after_segment=(sentence_count - 1) if sentence_count else None,
                )
                await post_event(ws_out_q, end_evt, overload_timeout=overload_timeout)
                return outcome

            # ---------- segment-boundary atomic sequence ----------
            # 1. Persist + allocate event_seq via accumulator (single src).
            #    The candidate-point flag is computed via the unified
            #    rule pre-filter so the transcript metadata and the Judge
            #    task's fast-path decision stay in lockstep (single source
            #    of truth, plan §5 P1.5).
            matched, rule_key = is_candidate(
                seg.text,
                sentence_count + 1,  # 1-indexed count including this segment
                config.candidate_rules,
                config=config,
            )
            is_candidate_point = matched
            sentence_evt = accumulator.append_and_emit(
                seg,
                current_agent.id,
                is_candidate_point=is_candidate_point,
                config_version=config.version,
            )
            # 2. Hand off to backpressure WS sender.
            await post_event(ws_out_q, sentence_evt, overload_timeout=overload_timeout)
            # 3. Dispatch candidate to Judge; await verdict (bounded wait).
            candidate_id = f"{current_msg_id}-s{sentence_count}"
            # Update sliding window *before* enqueueing so the candidate
            # carries the segment that triggered it.
            speaker_recent_sentences.append(seg.text)
            if len(speaker_recent_sentences) > 3:
                speaker_recent_sentences = speaker_recent_sentences[-3:]
            candidate = JudgeCandidate(
                candidate_id=candidate_id,
                session_id=session_id,
                speaker=current_agent.id,
                segment_text=seg.text,
                segment_order=sentence_count,
                message_id=current_msg_id,
                is_candidate_point=is_candidate_point,
                config_version=config.version,
                context={
                    "other_speaker": other_agent.id,
                    "other_interrupt_tendency": other_agent.interrupt_tendency,
                    "speaker_interrupt_tendency": current_agent.interrupt_tendency,
                    "speaker_recent_sentences": list(speaker_recent_sentences),
                    "rule_matched": rule_key or "",
                },
            )
            await judge_in_q.put(candidate)
            try:
                verdict = await asyncio.wait_for(
                    judge_out_q.get(), timeout=judge_timeout
                )
            except asyncio.TimeoutError:
                verdict = JudgeVerdict(
                    candidate_id=candidate_id,
                    interrupt=False,
                    reason="judge_timeout",
                )

            sentence_count += 1
            outcome.sentence_count = sentence_count
            outcome.last_segment_order = sentence_count - 1

            # 4. Apply verdict (after min_turn_sentences guard).
            if (
                verdict.interrupt
                and sentence_count >= config.min_turn_sentences
            ):
                # Delegate the teardown (aclose + mark_interruption +
                # close_turn + WS events) to the single-source executor
                # (plan §5 P1.5). If anything inside raises, the outer
                # except clauses below convert it to the appropriate
                # error path.
                await apply_interruption(
                    agent_iter=agent_iter,
                    accumulator=accumulator,
                    ws_out_q=ws_out_q,
                    interrupter_id=other_agent.id,
                    target_id=current_agent.id,
                    at_message=current_msg_id,
                    at_segment=outcome.last_segment_order,
                    reason=verdict.reason or "judge_interrupt",
                    rule_matched=verdict.rule_matched,
                    judge_raw_output=verdict.judge_raw_output,
                    judge_latency_ms=verdict.judge_latency_ms,
                    overload_timeout=overload_timeout,
                )
                outcome.end_reason = "interrupted"
                return outcome

            # 5. max_monologue_sentences forces a floor switch (not an
            #    interruption — interrupted=False).
            if sentence_count >= config.max_monologue_sentences:
                end_evt = accumulator.close_turn(
                    current_agent.id,
                    interrupted=False,
                    interrupted_after_segment=outcome.last_segment_order,
                )
                await post_event(ws_out_q, end_evt, overload_timeout=overload_timeout)
                outcome.end_reason = "max_monologue"
                return outcome

        # async for exited without break → agent stream naturally ended.
        outcome.end_reason = "natural"
        outcome.sentence_count = sentence_count
        outcome.last_segment_order = sentence_count - 1
        end_evt = accumulator.close_turn(
            current_agent.id,
            interrupted=False,
            interrupted_after_segment=(sentence_count - 1) if sentence_count else None,
        )
        await post_event(ws_out_q, end_evt, overload_timeout=overload_timeout)
        return outcome

    except WSOverload as exc:
        # Backpressure tripped — emit error + close turn defensively.
        outcome.end_reason = "error"
        outcome.error_code = "ws_protocol_error"
        outcome.error_message = str(exc)
        outcome.sentence_count = sentence_count
        outcome.last_segment_order = sentence_count - 1
        # Try to release the agent iterator; do not mask the WS error.
        try:
            await agent_iter.aclose()
        except Exception as aclose_err:
            logger.warning(
                "agent %s aclose failed during WS overload cleanup: %s",
                current_agent.id,
                aclose_err,
            )
        # Best-effort close_turn so finalize() doesn't choke on an open msg.
        _safe_close_turn(accumulator, current_agent.id, interrupted=True)
        return outcome

    except Exception as exc:
        # Agent streaming error OR aclose failure (plan P1.3.1 path 4).
        outcome.end_reason = "error"
        outcome.error_code = "internal_error"
        outcome.error_message = f"{type(exc).__name__}: {exc}"
        outcome.sentence_count = sentence_count
        outcome.last_segment_order = sentence_count - 1
        logger.exception(
            "agent %s turn errored: %s",
            current_agent.id,
            exc,
        )
        # Try one more aclose (idempotent on exhausted generators).
        try:
            await agent_iter.aclose()
        except Exception as aclose_err:
            logger.warning(
                "agent %s secondary aclose failed: %s",
                current_agent.id,
                aclose_err,
            )
        _safe_close_turn(accumulator, current_agent.id, interrupted=True)
        return outcome
    finally:
        # P1.3.1 cancellation contract: ALWAYS release the agent iterator.
        # On the interrupt / error paths we already aclose'd explicitly
        # above; this finally covers natural_end / max_monologue / graceful
        # stop, which ``return`` straight out of the try. Built-in async
        # generators make second aclose() a no-op, so double-calls are safe.
        try:
            await agent_iter.aclose()
        except Exception as aclose_err:
            # If we got here via the happy path, surface as error; if we
            # were already erroring out, just log and keep the original
            # error code (more informative than a generic "aclose failed").
            if outcome.end_reason != "error":
                outcome.end_reason = "error"
                outcome.error_code = "internal_error"
                outcome.error_message = f"aclose failed: {aclose_err}"
            logger.warning(
                "agent %s finally-aclose failed: %s",
                current_agent.id,
                aclose_err,
            )


def _safe_close_turn(
    accumulator: TranscriptAccumulator, speaker: str, *, interrupted: bool
) -> None:
    """Close the current turn if one is open. Best-effort, never raises.

    Called on error paths so :meth:`finalize` doesn't trip on an open
    message. Uses the accumulator's private ``_current_message`` sentinel
    because the public API exposes no ``is_turn_open()``.
    """
    if getattr(accumulator, "_current_message", None) is None:
        return
    try:
        end_evt = accumulator.close_turn(speaker, interrupted=interrupted)
        logger.info(
            "safe_close_turn: closed open turn for speaker=%s interrupted=%s seq=%s",
            speaker,
            interrupted,
            end_evt.event_seq,
        )
    except Exception as exc:
        logger.warning("safe_close_turn failed: %s", exc)


# ---------------------------------------------------------------------------
# Finalize + export
# ---------------------------------------------------------------------------


async def _finalize_and_export(
    *,
    accumulator: TranscriptAccumulator,
    ws_out_q: asyncio.Queue,
    out_dir: str | Path,
    state: FloorState,
    error_info: Optional[tuple[str, str]],
    overload_timeout: float,
    turn_open: bool,
    last_speaker: Optional[Agent],
) -> None:
    """Transition STOPPING → finalize → STOPPED; always export transcript.

    Called from the outermost try/finally. Idempotent: if finalize()
    already ran, exits without re-attempting. Transcript export runs
    unconditionally — on success it's the production artifact, on
    failure it's the partial artifact (plan §4.2 "任意异常路径必须经过
    STOPPING→STOPPED").
    """
    # 1. Emit error event if we arrived via the error path.
    if state is FloorState.ERROR and error_info is not None:
        err_evt = _build_error_event(error_info[0], error_info[1])
        try:
            await post_event(ws_out_q, err_evt, overload_timeout=overload_timeout)
        except WSOverload as exc:
            logger.warning("could not enqueue error event (overloaded): %s", exc)
        # ERROR → STOPPING (via export_partial). The actual partial export
        # happens below; the transition just advances the state machine.
        try:
            state = transition(state, FloorEvent.EXPORT_PARTIAL)
        except Exception:
            pass

    # 2. If a turn is still open (catastrophic mid-turn error), close it
    #    so finalize() doesn't refuse.
    if turn_open and last_speaker is not None:
        _safe_close_turn(accumulator, last_speaker.id, interrupted=True)

    # 3. finalize() → session_ended event. Skip if already finalized
    #    (e.g. an earlier clean exit ran it).
    transcript_url = f"/api/transcripts/{accumulator.get_transcript().session_id}"
    try:
        ended_evt = accumulator.finalize(transcript_url=transcript_url)
        try:
            state = transition(state, FloorEvent.FINALIZE_DONE)
        except Exception:
            pass
        try:
            await post_event(ws_out_q, ended_evt, overload_timeout=overload_timeout)
        except WSOverload as exc:
            logger.warning("could not enqueue session_ended (overloaded): %s", exc)
    except Exception as exc:
        logger.warning("accumulator.finalize failed: %s", exc)

    # 4. Always export (full or partial). The exporter writes the file and
    #    schema-validates. We catch+log so the sentinel below still runs.
    try:
        export_transcript(accumulator, view="production", out_dir=out_dir)
    except Exception as exc:
        logger.error("transcript export failed: %s", exc)

    # 5. Signal the ws_sender task to drain + exit. Use put_nowait: by now
    #    the queue is usually empty; if it's somehow full we still want
    #    the sentinel enqueued so the sender doesn't hang. Worst case the
    #    sentinel is dropped by QueueFull and the route's own close logic
    #    tears the sender down.
    try:
        ws_out_q.put_nowait(None)
    except asyncio.QueueFull:
        logger.warning("ws_out_q full at finalize sentinel; sender task will rely on route close")


__all__ = [
    "JudgeCandidate",
    "JudgeVerdict",
    "DEFAULT_JUDGE_TIMEOUT",
    "DEFAULT_MAX_TURNS",
    "run_session",
]
