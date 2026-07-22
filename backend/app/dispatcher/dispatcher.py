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
import json
import logging
import random
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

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
from app.storage.db import save_session as _history_save_session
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

# P3.3 §4.2.1 L1 fault tolerance: how many consecutive judge timeouts
# before the Dispatcher degrades to "no-interrupt" mode (and emits a
# one-shot ``judge_timeout`` warning event). The session continues —
# only the judge-dependent interruption path is suppressed.
DEFAULT_JUDGE_TIMEOUT_DEGRADATION_THRESHOLD: int = 3

# Type alias for the injectable RNG used by the interrupt_frequency gate
# (plan P2.1). Production passes ``random.random``; tests inject a
# deterministic stub so ``interrupt_frequency=0.0`` / ``1.0`` boundary
# cases can be exercised without flakiness.
RngFn = Callable[[], float]


def _default_rng() -> float:
    """Default RNG — indirection so tests can monkeypatch the module
    reference if they prefer not to thread the ``rng`` arg through
    :func:`run_session`."""
    return random.random()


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

    P3.3 §4.2.1 / §4.5 additions:
    * ``judge_timeout_streak`` — running count of consecutive judge
      timeouts, threaded across turns so the dispatcher can degrade to
      no-interrupt mode once it hits the threshold.
    * ``interrupt_skipped`` — True when the turn ended via natural /
      max_monologue specifically because the consecutive-interrupt cap
      forced a one-turn cooldown. Used by the dispatcher to reset the
      consecutive-interrupt counter (otherwise a long monologue after
      a forced cooldown would itself look like a streak continuation).
    """

    end_reason: str  # "natural" | "interrupted" | "max_monologue" | "error"
    sentence_count: int = 0
    last_segment_order: int = -1
    error_code: str = ""
    error_message: str = ""
    judge_timeout_streak: int = 0
    interrupt_skipped: bool = False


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
    rng: Optional[RngFn] = None,
    judge_timeout_threshold: int = DEFAULT_JUDGE_TIMEOUT_DEGRADATION_THRESHOLD,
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
    rng:
        Optional ``() -> float`` RNG used by the ``interrupt_frequency``
        probability gate (plan P2.1). Defaults to :func:`random.random`.
        Tests inject a deterministic stub for boundary-case coverage
        (``interrupt_frequency=0.0`` → never interrupt; ``1.0`` → always).
    judge_timeout_threshold:
        P3.3 §4.2.1 L1: how many consecutive ``judge_timeout`` verdicts
        before the Dispatcher degrades to "no-interrupt" mode (plan
        default 3). The session continues — only the judge-dependent
        interruption path is suppressed, and a one-shot ``error``
        event with code ``judge_timeout`` is emitted as a warning.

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

    # P2.1: RNG for the interrupt_frequency probability gate. Resolved
    # here (not in the signature default) so a ``None`` arg falls back
    # to the live :func:`random.random` rather than binding a stale
    # reference at def-time.
    rng_fn: RngFn = rng if rng is not None else _default_rng

    state: FloorState = FloorState.IDLE
    history: list[dict[str, str]] = []
    error_info: tuple[str, str] | None = None
    turn_open: bool = False
    current_agent: Optional[Agent] = None
    # P3.3 §4.5 speed-limit: count consecutive interruptions across turns.
    # Reset to 0 on any natural-end / max_monologue turn. When the counter
    # already equals ``config.max_consecutive_interruptions``, the next
    # judge-agreed interrupt is **skipped** for one turn (cooldown), forcing
    # the speaker to finish a full monologue before another interrupt can
    # fire. ``consecutive_interrupts`` then resets so the cycle can repeat.
    consecutive_interrupts: int = 0
    # P3.3 §4.2.1 L1: count consecutive ``judge_timeout`` verdicts; once
    # we hit ``judge_timeout_threshold`` we degrade to no-interrupt mode
    # for the rest of the session and emit one ``judge_timeout`` warning.
    consecutive_judge_timeouts: int = 0
    judge_degraded: bool = False
    judge_warn_emitted: bool = False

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
                rng=rng_fn,
                consecutive_interrupts=consecutive_interrupts,
                judge_degraded=judge_degraded,
                judge_timeout_threshold=judge_timeout_threshold,
            )
            turn_open = False  # _drive_one_turn always closes the turn (or errors)

            if outcome.end_reason == "error":
                error_info = (outcome.error_code, outcome.error_message)
                state = transition(state, FloorEvent.ERROR)
                break

            # P3.3 §4.2.1 L1: track consecutive judge timeouts across turns.
            # Once we hit the threshold the session degrades (no-interrupt
            # mode) and a one-shot warning event is emitted to the client.
            # The session does NOT abort — only the judge path is suppressed.
            consecutive_judge_timeouts = outcome.judge_timeout_streak
            if (
                not judge_degraded
                and consecutive_judge_timeouts >= judge_timeout_threshold
            ):
                judge_degraded = True
                logger.warning(
                    "session %s: judge timed out %d times consecutively; "
                    "degrading to no-interrupt mode",
                    sid,
                    consecutive_judge_timeouts,
                )
            if judge_degraded and not judge_warn_emitted:
                warn_evt = _build_error_event(
                    "judge_timeout",
                    f"Judge timed out {consecutive_judge_timeouts} times; "
                    "switching to no-interrupt mode.",
                )
                # Override the type so the client can distinguish a warning
                # from a fatal session error. The accumulator is the single
                # event source for protocol events, but warnings bypass it
                # by design — there is no ``emit_warning`` method.
                warn_evt.type = "warning"
                try:
                    await post_event(
                        ws_out_q, warn_evt, overload_timeout=overload_timeout
                    )
                except WSOverload as exc:
                    logger.warning(
                        "could not enqueue judge_timeout warning (overloaded): %s",
                        exc,
                    )
                judge_warn_emitted = True

            # P3.3 §4.5 speed-limit bookkeeping. Interrupt outcomes bump
            # the counter; non-interrupt outcomes reset it. When the
            # counter already equals the cap, _drive_one_turn skips the
            # interrupt for one turn and reports ``interrupt_skipped``,
            # after which we reset so the next interrupt can fire again.
            if outcome.end_reason == "interrupted":
                consecutive_interrupts += 1
            elif outcome.interrupt_skipped:
                consecutive_interrupts = 0
            else:
                # Natural end / max_monologue / graceful stop — the speaker
                # finished a full monologue, so the streak is broken.
                consecutive_interrupts = 0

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
    rng: RngFn,
    consecutive_interrupts: int = 0,
    judge_degraded: bool = False,
    judge_timeout_threshold: int = DEFAULT_JUDGE_TIMEOUT_DEGRADATION_THRESHOLD,
) -> _TurnOutcome:
    """Stream one speaker's monologue until natural end, interrupt, or error.

    Implements the segment-boundary atomic sequence (plan §5 P1.4) and the
    P1.3.1 cancellation contract (``aclose`` on every exit).

    Always closes the turn via :meth:`close_turn` before returning, except
    on the ``error`` path where the caller's ``_finalize_and_export``
    handles open-turn cleanup defensively.

    P3.3 §4.5 speed-limit: when ``consecutive_interrupts`` already equals
    ``config.max_consecutive_interruptions``, the next judge-agreed
    interrupt is skipped (one-turn cooldown) and the outcome reports
    ``interrupt_skipped=True`` so the dispatcher resets the streak.

    P3.3 §4.2.1 L1: when ``judge_degraded`` is True (set by the dispatcher
    after ``judge_timeout_threshold`` consecutive timeouts), judge
    candidates are not enqueued at all — we still consume any pending
    verdicts defensively but never interrupt.
    """
    outcome = _TurnOutcome(end_reason="natural")
    agent_iter = current_agent.stream_sentences(ctx)
    sentence_count = 0
    # P3.3 §4.2.1 L1: per-turn running tally of consecutive judge timeouts.
    # Bumped on every timeout verdict and reported via outcome so the
    # dispatcher can degrade once the streak crosses the threshold.
    local_judge_timeouts: int = 0
    # Sliding window of the current speaker's recent segment texts —
    # forwarded to the Judge via candidate.context so the LLM sees "the
    # last 1-3 sentences" without having to re-read the transcript.
    speaker_recent_sentences: list[str] = []

    # P3.3 §4.5: when the dispatcher enters this turn already at the
    # consecutive-interrupt cap, the next judge-agreed interrupt is
    # skipped for one turn (forced cooldown). The outcome reports
    # ``interrupt_skipped`` so the dispatcher resets the streak after.
    cooldown_active_on_entry = (
        config.max_consecutive_interruptions > 0
        and consecutive_interrupts >= config.max_consecutive_interruptions
    )
    # If the cooldown is active on entry, this turn cannot end via interrupt
    # (the if-condition below blocks it). So any non-error return path is
    # implicitly a skipped-interrupt outcome — record that once here.
    outcome.interrupt_skipped = cooldown_active_on_entry

    try:
        async for seg in agent_iter:
            # Honor graceful stop mid-turn.
            if stop_event is not None and stop_event.is_set():
                outcome.end_reason = "natural"
                outcome.sentence_count = sentence_count
                outcome.last_segment_order = sentence_count - 1
                outcome.judge_timeout_streak = local_judge_timeouts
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
            # P3.3 §4.2.1 L1: in degraded mode we skip the judge round-trip
            # entirely (no candidate enqueued, no verdict awaited). The
            # speaker streams uninterrupted for the rest of the session.
            if judge_degraded:
                sentence_count += 1
                outcome.sentence_count = sentence_count
                outcome.last_segment_order = sentence_count - 1
                # Fall through to max_monologue / natural-end checks.
                if sentence_count >= config.max_monologue_sentences:
                    end_evt = accumulator.close_turn(
                        current_agent.id,
                        interrupted=False,
                        interrupted_after_segment=outcome.last_segment_order,
                    )
                    await post_event(
                        ws_out_q, end_evt, overload_timeout=overload_timeout
                    )
                    outcome.end_reason = "max_monologue"
                    outcome.judge_timeout_streak = local_judge_timeouts
                    return outcome
                continue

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
                # P3.3 §4.2.1 L1: bump the consecutive-timeout streak. A
                # successful (non-timeout) verdict resets it below.
                local_judge_timeouts += 1
            else:
                # Reset the streak on any non-timeout verdict (success or
                # judge_exception / no_candidate / etc.) — only sustained
                # timeouts trigger degradation.
                if verdict.reason != "judge_timeout":
                    local_judge_timeouts = 0
            # Surface the running streak so the dispatcher can decide when
            # to degrade (and emit the one-shot warning).
            outcome.judge_timeout_streak = local_judge_timeouts

            sentence_count += 1
            outcome.sentence_count = sentence_count
            outcome.last_segment_order = sentence_count - 1

            # 4. Apply verdict (after min_turn_sentences guard).
            #
            # P2.1 interrupt_frequency probability gate: even when the
            # judge says "interrupt", we only fire with probability
            # ``config.interrupt_frequency``. Low → few interruptions,
            # high → many (plan §4.5 / AC5). The gate runs *after* the
            # min_turn_sentences guard so the floor-state contract
            # (JUDGE_YES_INTERRUPT only on actual interruptions) stays
            # honest — a skipped interrupt is treated as "no interrupt"
            # and the floor stays with the current speaker.
            #
            # P3.3 §4.5: also short-circuit when ``cooldown_active_on_entry``
            # — the previous turns already maxed out the consecutive-
            # interrupt cap, so this turn must let the speaker finish a
            # full monologue. We report ``interrupt_skipped`` so the
            # dispatcher resets the streak and the next interrupt can fire.
            if (
                verdict.interrupt
                and sentence_count >= config.min_turn_sentences
                and not cooldown_active_on_entry
            ):
                if rng() < config.interrupt_frequency:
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
                    outcome.judge_timeout_streak = local_judge_timeouts
                    return outcome
                # Frequency gate failed → treat as soft skip and keep
                # streaming the current speaker. Fall through to the
                # max_monologue / natural-end checks below.
                logger.debug(
                    "interrupt_frequency gate skipped candidate %s (freq=%.3f)",
                    candidate_id,
                    config.interrupt_frequency,
                )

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
                outcome.judge_timeout_streak = local_judge_timeouts
                return outcome

        # async for exited without break → agent stream naturally ended.
        outcome.end_reason = "natural"
        outcome.sentence_count = sentence_count
        outcome.last_segment_order = sentence_count - 1
        outcome.judge_timeout_streak = local_judge_timeouts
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
        outcome.judge_timeout_streak = local_judge_timeouts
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
        outcome.judge_timeout_streak = local_judge_timeouts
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


async def _persist_session_history(
    accumulator: TranscriptAccumulator, out_dir: str | Path
) -> None:
    """Auto-save session metadata to the SQLite history store.

    Builds the row from the accumulator's frozen transcript + the export
    directory, then writes it off the event loop. The wav path is filled
    only if a ``.tts.wav`` already exists at export time (TTS is normally a
    later, user-triggered action — the TTS completion hook in main.py
    patches ``audio_path`` onto this row once synthesis finishes).

    Never raises: history persistence is best-effort and must not break the
    session-end path that just exported a transcript successfully.
    """
    try:
        transcript = accumulator.get_transcript()
        segment_count = sum(len(m.segments) for m in transcript.messages)
        config_json = json.dumps(
            transcript.config.model_dump(mode="json"), ensure_ascii=False
        )
        out_root = Path(out_dir)
        transcript_path = out_root / f"{transcript.session_id}.json"
        audio_path = out_root / f"{transcript.session_id}.tts.wav"
        record = {
            "session_id": transcript.session_id,
            "topic": transcript.topic,
            "template": transcript.template,
            # Wall-clock ISO timestamp; the transcript only tracks monotonic
            # time (for duration), so the session-end moment is the best
            # "created_at" we can persist.
            "created_at": datetime.now().astimezone().isoformat(),
            "duration_seconds": float(transcript.metrics.duration_seconds),
            "segment_count": int(segment_count),
            "interruption_count": int(len(transcript.interruptions)),
            "config_json": config_json,
            "transcript_path": str(transcript_path),
            "audio_path": str(audio_path) if audio_path.is_file() else None,
            "fallback_count": None,
        }
        await asyncio.to_thread(_history_save_session, record)
        logger.info("session history saved: session=%s", transcript.session_id)
    except Exception as exc:
        logger.warning("session history save failed: %s", exc)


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

    P3.3: when ``state is ERROR`` (i.e. we arrived via an error path),
    the exporter is also asked to write a ``.partial.json`` marker file
    so downstream tooling can distinguish "completed" vs "truncated"
    sessions.
    """
    # P3.3: error path → partial marker.
    partial = state is FloorState.ERROR or error_info is not None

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
    #    P3.3: pass ``partial=True`` on error paths so the exporter also
    #    writes ``{session_id}.partial.json`` as an explicit marker.
    try:
        export_transcript(
            accumulator, view="production", out_dir=out_dir, partial=partial
        )
    except Exception as exc:
        logger.error("transcript export failed: %s", exc)

    # 4b. Persist session metadata to the SQLite history store so the
    #     history API can list/search/replay this session. Best-effort —
    #     a storage failure must never mask the transcript export that
    #     just succeeded (or the sentinel below). sqlite write runs off
    #     the event loop via asyncio.to_thread.
    await _persist_session_history(accumulator, out_dir)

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
    "RngFn",
    "run_session",
]
