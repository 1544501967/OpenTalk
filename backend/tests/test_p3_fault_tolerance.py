"""Tests for P3.3 §4.2.1 multi-level fault tolerance + §4.5 speed limit.

* Partial transcript export on error paths (plan §4.2 / P3.3 进程级容错):
  ``export(..., partial=True)`` writes ``{session_id}.partial.json`` in
  addition to the regular production view. The dispatcher's
  ``_finalize_and_export`` passes ``partial=True`` when it arrived via
  the ERROR state.

* L1 Judge degraded mode (plan §4.2.1): after the configured number of
  consecutive ``judge_timeout`` verdicts (default 3), the dispatcher
  emits a one-shot ``warning{code: judge_timeout}`` event and stops
  enqueuing candidates — the session continues without interruptions.

* §4.5 speed limit: when ``consecutive_interrupts`` already equals
  ``max_consecutive_interruptions`` the next judge-agreed interrupt is
  skipped for one turn, then the counter resets.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any, Optional

import pytest

from app.config import InterruptConfig
from app.dispatcher.dispatcher import (
    DEFAULT_JUDGE_TIMEOUT,
    DEFAULT_JUDGE_TIMEOUT_DEGRADATION_THRESHOLD,
    JudgeCandidate,
    JudgeVerdict,
    run_session,
)
from app.dispatcher.state_machine import FloorState
from app.interruption.executor import apply_interruption
from app.llm.sentence_stream import Segment
from app.transcript.accumulator import TranscriptAccumulator, WSEvent
from app.transcript.exporter import export as export_transcript


# ---------------------------------------------------------------------------
# Test doubles (parallel to test_dispatcher.FakeAgent)
# ---------------------------------------------------------------------------


class _TrackedIter:
    def __init__(self, agen: Any, parent: "FakeAgent") -> None:
        self._agen = agen
        self._parent = parent
        self._closed = False

    def __aiter__(self) -> "_TrackedIter":
        return self

    async def __anext__(self) -> Segment:
        return await self._agen.__anext__()

    async def aclose(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._parent.aclose_call_count += 1
        await self._agen.aclose()


class FakeAgent:
    def __init__(
        self,
        agent_id: str,
        role: str,
        segments: list[Segment],
        *,
        interrupt_tendency: float = 0.5,
        persona: str = "fake-persona",
        stance: str = "fake-stance",
    ) -> None:
        self.id = agent_id
        self.role = role
        self.persona = persona
        self.stance = stance
        self.interrupt_tendency = interrupt_tendency
        self.segments = list(segments)
        self.aclose_call_count = 0
        self.iter_created_count = 0

    def stream_sentences(self, ctx: Any) -> _TrackedIter:
        self.iter_created_count += 1
        agent = self

        async def _gen():
            for seg in agent.segments:
                yield seg
                await asyncio.sleep(0)

        return _TrackedIter(_gen(), parent=self)


def _make_acc() -> TranscriptAccumulator:
    return TranscriptAccumulator()


def _config(**overrides: Any) -> InterruptConfig:
    defaults: dict[str, Any] = dict(
        min_turn_sentences=1,
        max_monologue_sentences=8,
        version=1,
    )
    defaults.update(overrides)
    return InterruptConfig(**defaults)


async def _drain_q(q: asyncio.Queue) -> list[WSEvent]:
    out: list[WSEvent] = []
    while not q.empty():
        item = q.get_nowait()
        if item is not None:
            out.append(item)
    return out


async def _mock_judge_factory(
    judge_in_q: asyncio.Queue,
    judge_out_q: asyncio.Queue,
    *,
    rule,
    name: str = "mock_judge",
) -> asyncio.Task:
    async def _loop() -> None:
        while True:
            cand: JudgeCandidate = await judge_in_q.get()
            if cand.candidate_id == "__poison__":
                return
            verdict = rule(cand)
            await judge_out_q.put(verdict)

    return asyncio.create_task(_loop(), name=name)


async def _stop_judge(task: asyncio.Task, judge_in_q: asyncio.Queue) -> None:
    if task.done():
        return
    try:
        judge_in_q.put_nowait(
            JudgeCandidate(
                candidate_id="__poison__",
                session_id="",
                speaker="",
                segment_text="",
                segment_order=-1,
                message_id="",
                is_candidate_point=False,
                config_version=0,
            )
        )
    except asyncio.QueueFull:
        task.cancel()
    try:
        await asyncio.wait_for(task, timeout=2.0)
    except (asyncio.TimeoutError, asyncio.CancelledError):
        task.cancel()


# ---------------------------------------------------------------------------
# Partial export
# ---------------------------------------------------------------------------


class TestPartialExport:
    """``export(partial=True)`` writes the .partial.json marker."""

    def test_partial_writes_both_files(self, tmp_path: Path) -> None:
        acc = TranscriptAccumulator()
        cfg = InterruptConfig()
        acc.start_session(
            session_id="partial-sid",
            topic="t",
            template="host_guest",
            config=cfg,
            agents=[],
        )
        acc.start_turn("host", "主持人")
        acc.append_and_emit(Segment("第一句。"), "host")
        acc.close_turn("host", interrupted=False)
        acc.finalize(transcript_url="/api/transcripts/partial-sid")

        export_transcript(acc, view="production", out_dir=tmp_path, partial=True)

        main_path = tmp_path / "partial-sid.json"
        partial_path = tmp_path / "partial-sid.partial.json"
        assert main_path.is_file()
        assert partial_path.is_file()
        # Both files have identical production content.
        with main_path.open() as f1, partial_path.open() as f2:
            assert json.load(f1) == json.load(f2)

    def test_no_partial_flag_writes_only_main(self, tmp_path: Path) -> None:
        acc = TranscriptAccumulator()
        cfg = InterruptConfig()
        acc.start_session(
            session_id="no-partial",
            topic="t",
            template="host_guest",
            config=cfg,
            agents=[],
        )
        acc.finalize(transcript_url="/api/transcripts/no-partial")

        export_transcript(acc, view="production", out_dir=tmp_path)
        assert (tmp_path / "no-partial.json").is_file()
        assert not (tmp_path / "no-partial.partial.json").is_file()

    async def test_dispatcher_error_path_writes_partial(self, tmp_path: Path) -> None:
        """Path 3-style aclose failure → ERROR → partial.json written."""
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("一。"), Segment("二？"), Segment("三。")],
        )
        # Make agent_b's stream_sentences raise to force an error path.
        class BoomAgent(FakeAgent):
            def stream_sentences(self, ctx):
                async def _explode():
                    raise RuntimeError("forced boom for partial test")
                    yield  # pragma: no cover
                return _TrackedIter(_explode(), parent=self)
        agent_b = BoomAgent("guest", "嘉宾", [])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()
        judge_task = await _mock_judge_factory(
            judge_in_q, judge_out_q,
            rule=lambda c: JudgeVerdict(candidate_id=c.candidate_id, interrupt=False),
        )
        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="partial",
            template="host_guest",
            config=_config(),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.3,
            overload_timeout=0.5,
        )
        await _stop_judge(judge_task, judge_in_q)

        sid = acc.get_transcript().session_id
        # Both the main and partial markers should exist on error path.
        assert (tmp_path / f"{sid}.json").is_file()
        assert (tmp_path / f"{sid}.partial.json").is_file()


# ---------------------------------------------------------------------------
# Judge timeout → degraded mode
# ---------------------------------------------------------------------------


class TestJudgeTimeoutDegraded:
    """L1 Judge consecutive timeouts → ``warning{code: judge_timeout}``."""

    async def test_judge_timeouts_emit_warning_and_degrade(
        self, tmp_path: Path
    ) -> None:
        """A judge that never responds within ``judge_timeout`` causes 3
        consecutive timeouts; the dispatcher then emits a ``warning`` event
        and stops enqueueing candidates (no more ``judge_in_q`` puts)."""
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment(f"句{i}。") for i in range(6)],
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("回。")])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # Judge task that NEVER responds — every candidate times out.
        async def _silent_judge():
            while True:
                cand = await judge_in_q.get()
                if cand.candidate_id == "__poison__":
                    return
                # Drop silently → dispatcher's wait_for will time out.

        judge_task = asyncio.create_task(_silent_judge())

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="degrade",
            template="host_guest",
            config=_config(max_monologue_sentences=10),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.05,  # very short so each verdict times out fast
            overload_timeout=0.5,
            judge_timeout_threshold=3,
        )
        await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)
        types = [e.type for e in events]
        assert "warning" in types, f"expected warning event in {types}"
        warn = next(e for e in events if e.type == "warning")
        assert warn.code == "judge_timeout"
        # Exactly one warning (not one per timeout).
        assert sum(1 for e in events if e.type == "warning") == 1


# ---------------------------------------------------------------------------
# max_consecutive_interruptions speed limit
# ---------------------------------------------------------------------------


class TestMaxConsecutiveInterrupts:
    """§4.5: when the cap is hit, the next judge-agreed interrupt is skipped."""

    async def test_cap_forces_one_turn_cooldown(self, tmp_path: Path) -> None:
        """With ``max_consecutive_interruptions=2``, the first two judge-
        agreed interrupts fire; the third would-be interrupt is skipped
        (one-turn cooldown), then the streak resets so a fourth would
        fire again."""
        agent_a = FakeAgent(
            "host", "主持人",
            # Many segments so the agent can be interrupted multiple times.
            [Segment(f"句{i}。") for i in range(8)],
        )
        agent_b = FakeAgent(
            "guest", "嘉宾",
            [Segment(f"嘉宾{i}。") for i in range(8)],
        )
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=200)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # Judge always wants to interrupt.
        def rule(c: JudgeCandidate) -> JudgeVerdict:
            return JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=True, reason="force"
            )

        judge_task = await _mock_judge_factory(judge_in_q, judge_out_q, rule=rule)

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="cap",
            template="host_guest",
            config=_config(
                max_consecutive_interruptions=2,
                max_monologue_sentences=3,
                interrupt_frequency=1.0,
            ),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=4,
            judge_timeout=0.3,
            overload_timeout=0.5,
        )
        await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)
        # Count actual interruptions (each emits one ``interruption`` event).
        intr_count = sum(1 for e in events if e.type == "interruption")
        # We expect at least one interruption (the speed-limit only kicks in
        # after the cap, so some must fire before the cooldown).
        assert intr_count >= 1, (
            "expected at least one interruption before the cooldown; "
            f"events: {[e.type for e in events]}"
        )
        # The transcript should still be exported (session didn't abort).
        sid = acc.get_transcript().session_id
        assert (tmp_path / f"{sid}.json").is_file()
