"""Judge task: drains ``judge_in_q`` and emits verdicts on ``judge_out_q``
(plan §5 P1.5).

This is the long-running task that turns the Dispatcher's
:class:`~app.dispatcher.dispatcher.JudgeCandidate` payloads into
:class:`~app.dispatcher.dispatcher.JudgeVerdict` payloads. Replacing the
P1.4 mock with this loop is the bulk of P1.5.

Architecture (plan §5 P1.5 双队列)::

    Dispatcher ──put candidate──▶ judge_in_q ──▶ Judge Task
                                                   │
                                  rule pre-filter │
                                          │       │
                                  (no match) │    │ (match)
                                          ▼       ▼
                                  fast verdict   LLM judge
                                          │       │
                                          ▼       ▼
    Dispatcher ◀──put verdict──judge_out_q ◀──────┘

Per-candidate lifecycle
-----------------------
1. ``await judge_in_q.get()`` — pull the next candidate (blocks).
2. If ``candidate_id == POISON_CANDIDATE_ID`` → clean shutdown, return.
3. Run :func:`app.interruption.rule_candidates.is_candidate` (cheap, no LLM).
4. If pre-filter returns ``(False, None)`` → emit
   ``JudgeVerdict(interrupt=False, reason="no_candidate")`` without
   touching the LLM. This is the cost-saving fast path.
5. Otherwise resolve the *other* agent's persona + interrupt_tendency
   from ``agent_registry`` and call
   :func:`app.interruption.llm_judge.should_interrupt`.
6. Wrap the configured ``llm_stream_fn`` to capture the raw LLM output
   for the ``judge_raw_output`` debug field (plan §4.4.1).
7. Compute ``judge_latency_ms`` as ``(put_time − enqueued_at) * 1000``.
8. ``await judge_out_q.put(verdict)`` and loop.

Fault tolerance
---------------
Per-candidate exceptions are caught so a single malformed candidate or
transient LLM error cannot kill the task; a fallback verdict is emitted
instead. Catastrophic task-level crashes (e.g. the queue itself raising)
propagate to the caller — :func:`app.main._run_judge_with_restart`
re-starts the task once and converts a second crash into an
``internal_error`` session shutdown.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, Optional

from app.config import InterruptConfig
from app.dispatcher.dispatcher import JudgeCandidate, JudgeVerdict
from app.interruption.llm_judge import LLMStreamFn, should_interrupt
from app.interruption.rule_candidates import is_candidate

logger = logging.getLogger("opentalk.judge_task")

# Sentinel candidate_id used to signal clean shutdown. The main.py route
# handler enqueues a :class:`JudgeCandidate` with this id (and empty
# fields) after the Dispatcher exits so the judge task can observe it
# and return. Matches the historical ``"__poison__"`` literal used in
# the P1.4 mock.
POISON_CANDIDATE_ID: str = "__poison__"

# How many of the speaker's recent sentences to forward to the LLM.
# Plan §5 P1.5: "当前 speaker 最近 1–3 句"; 3 is the upper bound.
_RECENT_SENTENCE_WINDOW: int = 3


async def judge_loop(
    judge_in_q: asyncio.Queue,
    judge_out_q: asyncio.Queue,
    *,
    agent_registry: dict[str, Any],
    topic: str,
    config: InterruptConfig,
    llm_stream_fn: Optional[LLMStreamFn] = None,
) -> None:
    """Main judge loop — see module docstring.

    Parameters
    ----------
    judge_in_q, judge_out_q:
        Async queues shared with the Dispatcher. Unbounded by convention
        (the Dispatcher is the only putter of candidates; the judge is
        the only putter of verdicts).
    agent_registry:
        ``{agent_id: Agent}`` for resolving the interrupter's persona /
        ``interrupt_tendency``. Contains both speakers in a dual-agent
        session.
    topic:
        Session topic — forwarded to the judge prompt.
    config:
        Provides ``candidate_rules`` (pre-filter switches) and
        ``judge_temperature``.
    llm_stream_fn:
        Optional override for the LLM stream factory. Production leaves
        this ``None`` (uses :func:`app.llm.client.stream_chat`); tests
        inject a deterministic stub.

    Clean shutdown
    --------------
    Enqueue a :class:`JudgeCandidate` with
    ``candidate_id == POISON_CANDIDATE_ID``. The loop observes it and
    returns without emitting a verdict.
    """
    while True:
        candidate: JudgeCandidate = await judge_in_q.get()

        if candidate.candidate_id == POISON_CANDIDATE_ID:
            logger.info("judge_loop received poison sentinel; exiting cleanly")
            return

        try:
            verdict = await _process_candidate(
                candidate=candidate,
                agent_registry=agent_registry,
                topic=topic,
                config=config,
                llm_stream_fn=llm_stream_fn,
            )
        except Exception as exc:
            # Per-candidate catch-all: emit a fallback verdict and keep
            # the task alive. asyncio.CancelledError is a BaseException
            # (Py3.8+) so cancellation propagates correctly.
            logger.exception(
                "judge candidate %s raised unexpectedly: %s",
                candidate.candidate_id,
                exc,
            )
            latency_ms = (time.monotonic() - candidate.enqueued_at) * 1000.0
            verdict = JudgeVerdict(
                candidate_id=candidate.candidate_id,
                interrupt=False,
                reason="judge_exception",
                judge_latency_ms=latency_ms,
            )

        await judge_out_q.put(verdict)


async def _process_candidate(
    *,
    candidate: JudgeCandidate,
    agent_registry: dict[str, Any],
    topic: str,
    config: InterruptConfig,
    llm_stream_fn: Optional[LLMStreamFn],
) -> JudgeVerdict:
    """Run pre-filter + LLM judge for one candidate; build the verdict.

    Split out from :func:`judge_loop` so it can be ``await``-ed inside a
    single ``try`` and so the loop body stays shallow.

    P2.1 snapshot semantics: a hot ``update_config`` event may mutate the
    shared :class:`InterruptConfig` instance between any two ``await``
    points. To guarantee that one candidate's evaluation never observes
    a mix of old / new field values (plan P2.1 "绝不回溯当前正在评估的
    segment"), we deep-copy the config at entry and use the snapshot
    for the entire body. ``model_copy(deep=True)`` on a Pydantic v2
    model is cheap (a handful of scalar fields + a small dict).
    """
    # P2.1: snapshot config so mid-evaluation update_config can't
    # retroactively change the verdict for the segment that triggered
    # this candidate.
    cfg = config.model_copy(deep=True)

    # Latency baseline: enqueued_at → start-of-processing. Updated again
    # below to capture the full in-queue + LLM round-trip wall time.
    latency_ms = (time.monotonic() - candidate.enqueued_at) * 1000.0

    other_id = candidate.context.get("other_speaker") if candidate.context else None
    other_agent = agent_registry.get(other_id) if other_id else None

    # ---------------- 1. Rule pre-filter ----------------
    try:
        speaker_count = candidate.segment_order + 1
        matched, rule_key = is_candidate(
            candidate.segment_text,
            speaker_count,
            cfg.candidate_rules,
            config=cfg,
        )
    except Exception as exc:
        logger.exception(
            "is_candidate raised for candidate %s: %s",
            candidate.candidate_id,
            exc,
        )
        return JudgeVerdict(
            candidate_id=candidate.candidate_id,
            interrupt=False,
            reason="judge_prefilter_error",
            judge_latency_ms=latency_ms,
        )

    if not matched or rule_key is None:
        # Fast path: rule pre-filter said no. Skip the LLM call entirely
        # (plan §5 P1.5 cost saving). ``rule_matched=""`` keeps the
        # transcript field uncluttered on non-candidates.
        return JudgeVerdict(
            candidate_id=candidate.candidate_id,
            interrupt=False,
            reason="no_candidate",
            rule_matched="",
            judge_latency_ms=latency_ms,
        )

    # ---------------- 2. Resolve other agent ----------------
    if other_agent is None:
        logger.warning(
            "judge candidate %s: other_agent %r not in registry (have %s); "
            "emitting fallback verdict",
            candidate.candidate_id,
            other_id,
            sorted(agent_registry.keys()),
        )
        return JudgeVerdict(
            candidate_id=candidate.candidate_id,
            interrupt=False,
            reason="judge_missing_other_agent",
            rule_matched=rule_key,
            judge_latency_ms=latency_ms,
        )

    # ---------------- 3. Build LLM input ----------------
    speaker_recent = list(
        candidate.context.get("speaker_recent_sentences", [])
        if candidate.context
        else []
    )
    if not speaker_recent and candidate.segment_text:
        speaker_recent = [candidate.segment_text]
    # Trim to the window; judge prompt only takes the last 3 anyway, but
    # pre-trimming here keeps the captured raw output honest.
    speaker_recent = speaker_recent[-_RECENT_SENTENCE_WINDOW:]

    other_persona = getattr(other_agent, "persona", "")
    try:
        other_tendency = float(getattr(other_agent, "interrupt_tendency", 0.5))
    except (TypeError, ValueError):
        other_tendency = 0.5

    # ---------------- 4. LLM call (with raw capture) ----------------
    raw_chunks: list[str] = []

    if llm_stream_fn is not None:
        base_fn = llm_stream_fn
    else:
        # Lazy import so unit tests that monkeypatch ``stream_chat`` at
        # the module reference take effect even if ``should_interrupt``
        # would otherwise default to a snapshot taken at import time.
        from app.llm.client import stream_chat as base_fn

    async def _capturing_stream(model, messages, temperature):  # type: ignore[no-untyped-def]
        agen = base_fn(model, messages, temperature)
        async for tok in agen:
            if tok:
                raw_chunks.append(tok)
            yield tok

    interrupt, judge_reason = await should_interrupt(
        topic=topic,
        speaker_recent_sentences=speaker_recent,
        other_agent_persona=other_persona,
        other_agent_interrupt_tendency=other_tendency,
        candidate_reason=rule_key,
        config=cfg,
        llm_stream_fn=_capturing_stream,
    )

    # ---------------- 5. Build verdict ----------------
    # Recompute latency now that the LLM round-trip is done.
    latency_ms = (time.monotonic() - candidate.enqueued_at) * 1000.0
    return JudgeVerdict(
        candidate_id=candidate.candidate_id,
        interrupt=interrupt,
        reason=judge_reason,
        rule_matched=rule_key,
        judge_raw_output="".join(raw_chunks),
        judge_latency_ms=latency_ms,
    )


__all__ = [
    "POISON_CANDIDATE_ID",
    "judge_loop",
]
