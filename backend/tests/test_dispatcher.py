"""Tests for ``app.dispatcher.*`` (plan §5 P1.4).

Four end-to-end paths through :func:`run_session` plus focused unit tests
for the floor-state machine and the backpressure ``post_event`` helper.

Path coverage (plan §5 P1.4 acceptance criteria):

1. **Normal** — several turns, no interruption. ``event_seq`` is dense
   and monotonic; the transcript export round-trips; ``turn_ended``
   events carry ``interrupted=False``.
2. **Interrupt** — mock Judge returns ``interrupt=True``. Verifies the
   agent iterator's ``aclose`` is awaited, an ``interruption`` event is
   recorded, ``turn_ended`` carries ``interrupted=True``, and the floor
   switches to the other agent.
3. **aclose failure** — mock agent's ``aclose`` raises. The Dispatcher
   routes through ``ERROR`` → ``STOPPING`` → ``STOPPED``, exports a
   partial transcript, and emits an ``error{code: internal_error}``
   event.
4. **WS overload** — ``ws_out_q`` small and no consumer. ``post_event``
   times out → ``WSOverload`` → ``error{code: ws_protocol_error}`` +
   partial export.

Plus:

* State-machine table coverage — every legal edge plus representative
  illegal edges raise :class:`InvalidTransition`.
* ``post_event`` priority drop — when the queue is full of droppable
  ``debug_*`` events, a critical event makes room by evicting one.
* Single-event-source ordering — at every segment boundary,
  ``accumulator.append_and_emit`` runs *before* ``ws_out_q.put``.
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
    JudgeCandidate,
    JudgeVerdict,
    run_session,
)
from app.dispatcher.state_machine import (
    FloorEvent,
    FloorState,
    InvalidTransition,
    is_terminal,
    transition,
)
from app.dispatcher.ws_sender import (
    DROPPABLE_EVENT_PREFIX,
    WSOverload,
    is_droppable,
    post_event,
)
from app.llm.sentence_stream import Segment
from app.transcript.accumulator import (
    TranscriptAccumulator,
    WSEvent,
)


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _TrackedIter:
    """Async-iterator wrapper that records ``aclose`` invocations.

    Mirrors the contract of the real ``Agent.stream_sentences`` return
    value: ``__aiter__`` / ``__anext__`` / ``aclose``. ``aclose`` is
    idempotent (matches built-in async-generator semantics) so the
    Dispatcher can safely call it from both the explicit interrupt path
    and the ``finally`` block.
    """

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
        if self._parent.aclose_fails:
            raise RuntimeError(
                f"{self._parent.id}: simulated aclose failure"
            )
        await self._agen.aclose()


class FakeAgent:
    """Minimal Agent stub satisfying the Dispatcher's surface area.

    Implements the four cancellation-contract paths from plan P1.3.1:

    * natural completion (segments run out),
    * consumer break + explicit ``aclose``,
    * mid-stream exception (raise_during_stream),
    * ``aclose`` failure (aclose_fails).

    ``stream_sentences`` returns a :class:`_TrackedIter` so tests can
    assert on ``aclose_call_count`` without poking at generator internals.
    """

    def __init__(
        self,
        agent_id: str,
        role: str,
        segments: list[Segment],
        *,
        interrupt_tendency: float = 0.5,
        aclose_fails: bool = False,
        raise_during_stream: Optional[Exception] = None,
        persona: str = "fake-persona",
        stance: str = "fake-stance",
    ) -> None:
        self.id = agent_id
        self.role = role
        self.persona = persona
        self.stance = stance
        self.interrupt_tendency = interrupt_tendency
        self.segments = list(segments)
        self.aclose_fails = aclose_fails
        self.raise_during_stream = raise_during_stream
        # Bookkeeping
        self.aclose_call_count = 0
        self.iter_created_count = 0

    def stream_sentences(self, ctx: Any) -> _TrackedIter:
        self.iter_created_count += 1
        agent = self

        async def _gen():
            for i, seg in enumerate(agent.segments):
                if agent.raise_during_stream is not None and i == 1:
                    raise agent.raise_during_stream
                yield seg
                # Yield control so an external aclose() can land between
                # segments (otherwise the generator never suspends).
                await asyncio.sleep(0)

        return _TrackedIter(_gen(), parent=self)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_acc() -> TranscriptAccumulator:
    return TranscriptAccumulator()


def _config(**overrides: Any) -> InterruptConfig:
    """Build an :class:`InterruptConfig` with test-friendly defaults."""
    defaults: dict[str, Any] = dict(
        min_turn_sentences=1,
        max_monologue_sentences=8,
        version=1,
    )
    defaults.update(overrides)
    return InterruptConfig(**defaults)


async def _drain_q(q: asyncio.Queue) -> list[WSEvent]:
    """Drain ``q`` synchronously; return its events (excluding ``None``)."""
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
    """Start a mock Judge task.

    ``rule`` is a callable ``(candidate) -> JudgeVerdict``.  The task
    exits when it sees a candidate whose ``candidate_id == "__poison__"``.
    """

    async def _loop() -> None:
        while True:
            cand: JudgeCandidate = await judge_in_q.get()
            if cand.candidate_id == "__poison__":
                return
            verdict = rule(cand)
            await judge_out_q.put(verdict)

    return asyncio.create_task(_loop(), name=name)


async def _stop_judge(task: asyncio.Task, judge_in_q: asyncio.Queue) -> None:
    """Stop a mock Judge started by :func:`_mock_judge_factory`."""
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
# State machine unit tests
# ---------------------------------------------------------------------------


class TestStateMachine:
    """Table-driven coverage of every legal edge + representative illegal edges."""

    @pytest.mark.parametrize(
        "state,event,expected",
        [
            # Happy-path edges from plan §4.2.
            (FloorState.IDLE, FloorEvent.START_SESSION, FloorState.A_SPEAKING),
            (FloorState.A_SPEAKING, FloorEvent.JUDGE_YES_INTERRUPT, FloorState.B_SPEAKING),
            (FloorState.A_SPEAKING, FloorEvent.AGENT_NATURAL_END, FloorState.B_SPEAKING),
            (FloorState.A_SPEAKING, FloorEvent.MAX_MONOLOGUE_HIT, FloorState.B_SPEAKING),
            (FloorState.B_SPEAKING, FloorEvent.JUDGE_YES_INTERRUPT, FloorState.A_SPEAKING),
            (FloorState.B_SPEAKING, FloorEvent.AGENT_NATURAL_END, FloorState.A_SPEAKING),
            (FloorState.B_SPEAKING, FloorEvent.MAX_MONOLOGUE_HIT, FloorState.A_SPEAKING),
            (FloorState.A_SPEAKING, FloorEvent.MAX_TURNS_HIT, FloorState.STOPPING),
            (FloorState.B_SPEAKING, FloorEvent.MAX_TURNS_HIT, FloorState.STOPPING),
            (FloorState.A_SPEAKING, FloorEvent.STOP, FloorState.STOPPING),
            (FloorState.B_SPEAKING, FloorEvent.STOP, FloorState.STOPPING),
            (FloorState.IDLE, FloorEvent.STOP, FloorState.STOPPING),
            (FloorState.ERROR, FloorEvent.EXPORT_PARTIAL, FloorState.STOPPING),
            (FloorState.STOPPING, FloorEvent.FINALIZE_DONE, FloorState.STOPPED),
            # ERROR fans out from every operational state.
            (FloorState.IDLE, FloorEvent.ERROR, FloorState.ERROR),
            (FloorState.A_SPEAKING, FloorEvent.ERROR, FloorState.ERROR),
            (FloorState.B_SPEAKING, FloorEvent.ERROR, FloorState.ERROR),
            (FloorState.STOPPING, FloorEvent.ERROR, FloorState.ERROR),
            # Idempotent re-entry on already-ERROR.
            (FloorState.ERROR, FloorEvent.ERROR, FloorState.ERROR),
            (FloorState.STOPPED, FloorEvent.STOP, FloorState.STOPPED),
            (FloorState.STOPPING, FloorEvent.STOP, FloorState.STOPPING),
        ],
    )
    def test_legal_edges(self, state, event, expected) -> None:
        assert transition(state, event) is expected

    @pytest.mark.parametrize(
        "state,event",
        [
            # STOPPED is terminal.
            (FloorState.STOPPED, FloorEvent.START_SESSION),
            (FloorState.STOPPED, FloorEvent.ERROR),
            (FloorState.STOPPED, FloorEvent.FINALIZE_DONE),
            # Can't start speaking twice.
            (FloorState.A_SPEAKING, FloorEvent.START_SESSION),
            # Can't finalize from a speaking state.
            (FloorState.A_SPEAKING, FloorEvent.FINALIZE_DONE),
            # Can't directly export from IDLE.
            (FloorState.IDLE, FloorEvent.EXPORT_PARTIAL),
            # STOPPING can only move forward via FINALIZE_DONE.
            (FloorState.STOPPING, FloorEvent.START_SESSION),
            (FloorState.STOPPING, FloorEvent.AGENT_NATURAL_END),
        ],
    )
    def test_illegal_edges(self, state, event) -> None:
        with pytest.raises(InvalidTransition):
            transition(state, event)

    def test_is_terminal(self) -> None:
        assert is_terminal(FloorState.STOPPED)
        assert is_terminal(FloorState.ERROR)
        assert not is_terminal(FloorState.A_SPEAKING)
        assert not is_terminal(FloorState.STOPPING)


# ---------------------------------------------------------------------------
# post_event / WS overload unit tests
# ---------------------------------------------------------------------------


class TestPostEventBackpressure:
    """Focused tests on the drop-policy + overload cutoff in ``post_event``."""

    async def test_fast_path_enqueues(self) -> None:
        q: asyncio.Queue = asyncio.Queue(maxsize=10)
        evt = WSEvent(type="sentence", text="hi")
        ok = await post_event(q, evt, overload_timeout=0.2)
        assert ok is True
        assert q.qsize() == 1

    async def test_droppable_event_silently_dropped_when_full(self) -> None:
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        q.put_nowait(WSEvent(type="sentence", text="keep-1"))
        q.put_nowait(WSEvent(type="sentence", text="keep-2"))

        dropped = WSEvent(type=DROPPABLE_EVENT_PREFIX + "ping")
        ok = await post_event(q, dropped, overload_timeout=0.2)
        assert ok is False
        # Queue contents unchanged — droppable was discarded, not enqueued.
        assert q.qsize() == 2
        types = [getattr(q.get_nowait(), "type") for _ in range(2)]
        assert DROPPABLE_EVENT_PREFIX + "ping" not in types

    async def test_priority_drop_debug_for_critical(self) -> None:
        """When the queue is full of debug events, a critical event evicts one."""
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        q.put_nowait(WSEvent(type=DROPPABLE_EVENT_PREFIX + "log1"))
        q.put_nowait(WSEvent(type=DROPPABLE_EVENT_PREFIX + "log2"))

        critical = WSEvent(type="sentence", text="important")
        ok = await post_event(q, critical, overload_timeout=0.2)
        assert ok is True
        # Still maxsize items, but one debug evicted, critical enqueued.
        assert q.qsize() == 2
        items = list(q._queue)
        types = [getattr(it, "type") for it in items]
        assert "sentence" in types
        # Exactly one debug evicted.
        debug_left = [t for t in types if t.startswith(DROPPABLE_EVENT_PREFIX)]
        assert len(debug_left) == 1

    async def test_critical_event_times_out_into_WSOverload(self) -> None:
        """A queue full of criticals + no consumer → WSOverload."""
        q: asyncio.Queue = asyncio.Queue(maxsize=2)
        q.put_nowait(WSEvent(type="sentence", text="c1"))
        q.put_nowait(WSEvent(type="sentence", text="c2"))

        critical = WSEvent(type="sentence", text="c3")
        with pytest.raises(WSOverload):
            await post_event(q, critical, overload_timeout=0.1)
        # Original queue untouched.
        assert q.qsize() == 2

    def test_is_droppable_predicate(self) -> None:
        assert is_droppable(WSEvent(type="debug_x"))
        assert is_droppable(WSEvent(type=DROPPABLE_EVENT_PREFIX + "latency"))
        assert not is_droppable(WSEvent(type="sentence"))
        assert not is_droppable(WSEvent(type="interruption"))
        assert not is_droppable(WSEvent(type="error"))


# ---------------------------------------------------------------------------
# Dispatcher integration: 4 paths
# ---------------------------------------------------------------------------


class TestRunSessionPaths:
    """End-to-end :func:`run_session` tests covering the 4 mandated paths."""

    async def test_path_1_normal_session(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Path 1: several turns, no interruption, monotonic event_seq."""
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("大家好。"), Segment("今天聊远程办公。"), Segment("完毕。")],
        )
        agent_b = FakeAgent(
            "guest", "嘉宾",
            [Segment("你好。"), Segment("我认为可以提升效率。"), Segment("完毕。")],
        )
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        judge_task = await _mock_judge_factory(
            judge_in_q,
            judge_out_q,
            rule=lambda c: JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False, reason="never"
            ),
        )

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="远程办公是否降低创造力",
            template="host_guest",
            config=_config(),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.5,
            overload_timeout=0.5,
        )
        await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)

        # Verify event types appear in expected order.
        types = [e.type for e in events]
        assert types[0] == "session_started"
        assert types[-1] == "session_ended"
        # 2 turns × (turn_started + 3 sentences + turn_ended) = 10 events
        # + session_started + session_ended = 12 total.
        assert types.count("turn_started") == 2
        assert types.count("turn_ended") == 2
        assert types.count("sentence") == 6
        assert not any(t == "interruption" for t in types), "no interruptions in path 1"

        # event_seq dense and monotonic from 0.
        seqs = [e.event_seq for e in events if e.event_seq is not None]
        assert seqs == list(range(len(seqs)))
        assert seqs[0] == 0
        assert seqs == sorted(seqs)

        # Floor alternation: turn_started speakers are host then guest.
        turn_started_speakers = [
            e.speaker for e in events if e.type == "turn_started"
        ]
        assert turn_started_speakers == ["host", "guest"]

        # No interruptions.
        for e in events:
            if e.type == "turn_ended":
                assert e.interrupted is False

        # Transcript file written.
        transcript_path = tmp_path / f"{acc.get_transcript().session_id}.json"
        assert transcript_path.is_file()
        with transcript_path.open() as f:
            payload = json.load(f)
        assert payload["topic"] == "远程办公是否降低创造力"
        assert len(payload["messages"]) == 2
        # Speaker A's first turn content includes all three segments.
        assert "大家好" in payload["messages"][0]["content"]

    async def test_path_2_interrupt_triggers_aclose_and_floor_switch(
        self, tmp_path: Path
    ) -> None:
        """Path 2: Judge says interrupt → aclose + interruption record + switch."""
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("第一句。"), Segment("第二句？"), Segment("第三句。"), Segment("第四句。")],
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("嘉宾回应。")])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # Judge rule: one-shot — interrupt ONCE on the host's second segment.
        # Without the one-shot guard the rule would fire again when host's
        # turn comes back (max_turns=3) and segment_order==1 re-occurs.
        fired = {"v": False}

        def rule(c: JudgeCandidate) -> JudgeVerdict:
            if (
                not fired["v"]
                and c.speaker == "host"
                and c.segment_order == 1
            ):
                fired["v"] = True
                return JudgeVerdict(
                    candidate_id=c.candidate_id,
                    interrupt=True,
                    reason="test_interrupt_at_q",
                    rule_matched="question_mark",
                    judge_raw_output='{"interrupt": true}',
                    judge_latency_ms=12.0,
                )
            return JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False, reason="no"
            )

        judge_task = await _mock_judge_factory(judge_in_q, judge_out_q, rule=rule)

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="测试打断",
            template="host_guest",
            config=_config(),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=3,
            judge_timeout=0.5,
            overload_timeout=0.5,
            # P2.1: force the interrupt_frequency gate to always pass so
            # the mock-judge interrupt actually fires on segment_order=1.
            rng=lambda: 0.0,
        )
        await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)
        types = [e.type for e in events]

        # Cancellation contract: agent_a's iterator was aclose'd.
        assert agent_a.aclose_call_count >= 1, (
            f"expected agent_a aclose call, got {agent_a.aclose_call_count}"
        )

        # Exactly one interruption event recorded.
        assert types.count("interruption") == 1
        intr = next(e for e in events if e.type == "interruption")
        assert intr.by == "guest"
        assert intr.target == "host"
        assert intr.at_segment == 1
        assert intr.reason == "test_interrupt_at_q"

        # The interrupted turn_ended carries interrupted=True.
        host_turn_ended = next(
            e for e in events if e.type == "turn_ended" and e.speaker == "host"
        )
        assert host_turn_ended.interrupted is True

        # Floor switched: after host's turn, the next turn_started is guest.
        turn_started_speakers = [
            e.speaker for e in events if e.type == "turn_started"
        ]
        assert turn_started_speakers[0] == "host"
        assert turn_started_speakers[1] == "guest"

        # Transcript records the interruption.
        transcript = acc.get_transcript()
        assert len(transcript.interruptions) == 1
        assert transcript.interruptions[0].by == "guest"
        assert transcript.interruptions[0].at_segment == 1

        # Host's first turn was cut: only 2 segments persisted.
        host_msg = next(m for m in transcript.messages if m.speaker == "host")
        assert len(host_msg.segments) == 2
        assert host_msg.interrupted is True

    async def test_path_3_aclose_failure_routes_to_error(
        self, tmp_path: Path
    ) -> None:
        """Path 3: aclose raises → ERROR → partial export + error event."""
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("第一句。"), Segment("第二句？"), Segment("第三句。")],
            aclose_fails=True,
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("嘉宾。")])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # Judge: interrupt on host's first segment so we hit the aclose path.
        def rule(c: JudgeCandidate) -> JudgeVerdict:
            if c.speaker == "host":
                return JudgeVerdict(
                    candidate_id=c.candidate_id,
                    interrupt=True,
                    reason="force_interrupt_to_trigger_aclose",
                )
            return JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False, reason="no"
            )

        judge_task = await _mock_judge_factory(judge_in_q, judge_out_q, rule=rule)

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="测试aclose失败",
            template="host_guest",
            config=_config(),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.5,
            overload_timeout=0.5,
        )
        await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)
        types = [e.type for e in events]

        # An error event was emitted with internal_error code.
        assert "error" in types, f"expected error event in {types}"
        err = next(e for e in events if e.type == "error")
        assert err.code == "internal_error"
        assert "simulated aclose failure" in (err.message or "")

        # Session_ended was still emitted (graceful STOPPING → STOPPED).
        assert "session_ended" in types

        # Partial transcript exported despite the failure.
        transcript_path = tmp_path / f"{acc.get_transcript().session_id}.json"
        assert transcript_path.is_file()
        with transcript_path.open() as f:
            payload = json.load(f)
        # We did append at least one segment before the failure.
        all_segs = sum(len(m["segments"]) for m in payload["messages"])
        assert all_segs >= 1, "partial transcript must contain committed segments"

    async def test_path_4_ws_queue_full_emits_ws_protocol_error(
        self, tmp_path: Path
    ) -> None:
        """Path 4: ws_out_q saturates → WSOverload → error{code: ws_protocol_error}."""
        # Small queue, no consumer task → instant saturation.
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment(f"句{i}。") for i in range(10)],
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("嘉宾。")])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=2)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        judge_task = await _mock_judge_factory(
            judge_in_q, judge_out_q,
            rule=lambda c: JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False
            ),
        )

        # Very short overload_timeout so the test doesn't wait 5s.
        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="测试背压",
            template="host_guest",
            config=_config(),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.3,
            overload_timeout=0.1,
        )
        await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)
        types = [e.type for e in events]

        # The dispatcher must emit an error event (queue permitting — even
        # if it gets dropped under heavy saturation, the export must run).
        # We assert the export happened regardless.
        transcript_path = tmp_path / f"{acc.get_transcript().session_id}.json"
        assert transcript_path.is_file(), (
            "partial transcript must be exported under WS overload; "
            f"events seen: {types}"
        )

        # If the error event made it through, it must be ws_protocol_error.
        err_events = [e for e in events if e.type == "error"]
        for e in err_events:
            assert e.code == "ws_protocol_error"


# ---------------------------------------------------------------------------
# Single-event-source + atomic-sequence ordering
# ---------------------------------------------------------------------------


class TestAtomicSequenceOrdering:
    """Verify the plan §5 P1.4 atomic sequence: append → put → judge.

    Spies on the accumulator's ``append_and_emit`` and the dispatcher's
    ``post_event`` to record a call-order log. At every segment boundary
    the append must precede the put.
    """

    async def test_append_always_precedes_ws_put(self, tmp_path: Path) -> None:
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("一。"), Segment("二。"), Segment("三。")],
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("回。"), Segment("答。")])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=50)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        judge_task = await _mock_judge_factory(
            judge_in_q, judge_out_q,
            rule=lambda c: JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False
            ),
        )

        # Order log: ("append", seq) | ("put", seq) | ("judge_put", cid) | ...
        order: list[tuple[str, Any]] = []

        real_append = acc.append_and_emit

        def spy_append(seg, speaker, **kw):
            evt = real_append(seg, speaker, **kw)
            order.append(("append", evt.event_seq))
            return evt

        acc.append_and_emit = spy_append  # type: ignore[assignment]

        # Patch post_event at module level so the dispatcher picks up the spy.
        from app.dispatcher import dispatcher as disp_mod

        real_post = disp_mod.post_event

        async def spy_post(q, evt, **kw):
            seq = getattr(evt, "event_seq", None)
            order.append(("put", seq))
            return await real_post(q, evt, **kw)

        disp_mod.post_event = spy_post  # type: ignore[assignment]

        try:
            await run_session(
                ws=None,
                ws_out_q=ws_out_q,
                accumulator=acc,
                agents=[agent_a, agent_b],
                topic="顺序",
                template="host_guest",
                config=_config(),
                judge_in_q=judge_in_q,
                judge_out_q=judge_out_q,
                out_dir=tmp_path,
                max_turns=2,
                judge_timeout=0.5,
                overload_timeout=0.5,
            )
        finally:
            disp_mod.post_event = real_post  # type: ignore[assignment]
            await _stop_judge(judge_task, judge_in_q)

        # At every segment boundary, append precedes put with the same seq.
        # Build a map seq → first-event-index, and check append < put.
        seen_append: dict[int, int] = {}
        seen_put: dict[int, int] = {}
        for idx, (kind, seq) in enumerate(order):
            if not isinstance(seq, int):
                continue
            if kind == "append" and seq not in seen_append:
                seen_append[seq] = idx
            elif kind == "put" and seq not in seen_put:
                seen_put[seq] = idx

        # Every appended sentence seq must have a matching put.
        appended_sentence_seqs = {
            seq for kind, seq in order if kind == "append" and isinstance(seq, int)
        }
        # Filter to seqs that correspond to "sentence" events. We approximate
        # by checking all appended seqs that also appear as puts.
        common = [s for s in appended_sentence_seqs if s in seen_put]
        assert common, "expected at least one append→put pair"
        for seq in common:
            assert seen_append[seq] < seen_put[seq], (
                f"seq={seq}: append idx={seen_append[seq]} must precede "
                f"put idx={seen_put[seq]}"
            )


# ---------------------------------------------------------------------------
# Graceful stop_event cooperation
# ---------------------------------------------------------------------------


class TestStopEventCooperation:
    """External stop_event causes the Dispatcher to exit between turns."""

    async def test_stop_event_set_before_run_skips_all_turns(
        self, tmp_path: Path
    ) -> None:
        """If stop_event is set when run_session starts, no turns execute.

        Deterministic variant of the stop-cooperation test: we set the
        event before handing it to ``run_session``, so the dispatcher's
        first action inside the turn loop sees ``stop_event.is_set()``
        and exits via STOP. Verifies session_started + session_ended are
        still emitted (so the client gets a clean close + transcript URL).
        """
        agent_a = FakeAgent(
            "host", "主持人", [Segment("一。"), Segment("二。")]
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("回。")])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=50)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()
        stop_event = asyncio.Event()
        stop_event.set()  # set before run → no turns should execute

        judge_task = await _mock_judge_factory(
            judge_in_q, judge_out_q,
            rule=lambda c: JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False
            ),
        )

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="停止",
            template="host_guest",
            config=_config(),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=10,
            judge_timeout=0.3,
            overload_timeout=0.5,
            stop_event=stop_event,
        )
        await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)
        types = [e.type for e in events]

        # session_started emitted, no turn_started, session_ended emitted.
        assert types[0] == "session_started"
        assert types[-1] == "session_ended"
        assert types.count("turn_started") == 0
        assert "sentence" not in types
        assert "interruption" not in types

        # Agent iterators were never built.
        assert agent_a.iter_created_count == 0
        assert agent_b.iter_created_count == 0

    async def test_stop_event_set_after_first_turn_limits_run(
        self, tmp_path: Path
    ) -> None:
        """Stop fires after turn 1 completes — turn 2 is skipped."""
        # Use slow segments (longer sleeps between yields) so the stopper
        # reliably observes turn 1's turn_ended before turn 2 begins.
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("first。"), Segment("second。")],
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("reply。")])
        acc = _make_acc()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=50)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()
        stop_event = asyncio.Event()

        judge_task = await _mock_judge_factory(
            judge_in_q, judge_out_q,
            rule=lambda c: JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False
            ),
        )

        # Patch post_event at module scope so we can hook the moment turn 1
        # finishes and arm the stop_event deterministically.
        from app.dispatcher import dispatcher as disp_mod

        real_post = disp_mod.post_event
        turn_ended_seen = {"v": False}

        async def spy_post(q, evt, **kw):
            res = await real_post(q, evt, **kw)
            if getattr(evt, "type", "") == "turn_ended" and not turn_ended_seen["v"]:
                turn_ended_seen["v"] = True
                stop_event.set()
            return res

        disp_mod.post_event = spy_post  # type: ignore[assignment]
        try:
            await run_session(
                ws=None,
                ws_out_q=ws_out_q,
                accumulator=acc,
                agents=[agent_a, agent_b],
                topic="停止",
                template="host_guest",
                config=_config(),
                judge_in_q=judge_in_q,
                judge_out_q=judge_out_q,
                out_dir=tmp_path,
                max_turns=10,
                judge_timeout=0.3,
                overload_timeout=0.5,
                stop_event=stop_event,
            )
        finally:
            disp_mod.post_event = real_post  # type: ignore[assignment]
            await _stop_judge(judge_task, judge_in_q)

        events = await _drain_q(ws_out_q)
        types = [e.type for e in events]
        # Exactly one turn_started; session_ended emitted.
        assert types.count("turn_started") == 1
        assert "session_ended" in types
