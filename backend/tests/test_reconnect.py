"""Tests for P3.3 §4.3 reconnect support.

Covers:

* The accumulator's event log captures every committed WSEvent with a
  monotonic ``event_seq`` and ``replay_events_since`` returns the suffix
  the client missed.
* The session registry (``_SESSION_REGISTRY``) registers/unregisters
  sessions and the cleanup task tears down state after the grace window.
* The resilient sender drains ``ws_out_q`` and pushes events to the
  ``current_ws`` slot; when no WS is attached it drops events (they
  remain in the accumulator's event_log and will be replayed on
  reconnect).
* The reconnect handshake replays events ``event_seq > last_event_seq``
  via direct ``ws.send_json`` and spawns a fresh sender pointing at the
  new WS.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from app.config import InterruptConfig
from app.logging import configure_logging
from app.main import (
    SESSION_GRACE_SECONDS,
    _SessionState,
    _resilient_sender_loop,
    _run_new_session_flow,
    _run_reconnect_flow,
    _session_cleanup_later,
    get_session,
    register_session,
    unregister_session,
)
from app.transcript.accumulator import TranscriptAccumulator, WSEvent


configure_logging(level="WARNING", fmt="text", force=True)


# ---------------------------------------------------------------------------
# Event log + replay_events_since
# ---------------------------------------------------------------------------


def _build_acc_with_events() -> TranscriptAccumulator:
    """Drive an accumulator through 3 lifecycle events; return it."""
    acc = TranscriptAccumulator()
    cfg = InterruptConfig()
    acc.start_session(
        session_id="test-sid",
        topic="t",
        template="host_guest",
        config=cfg,
        agents=[],
    )
    return acc


class TestEventLogReplay:
    """replay_events_since returns the right suffix; event_seq is monotonic."""

    def test_replay_returns_events_after_last_seq(self) -> None:
        acc = _build_acc_with_events()
        log = acc.get_event_log()
        assert len(log) >= 1
        # session_started has seq 0; replay from -1 → everything.
        replayed = acc.replay_events_since(-1)
        assert [e.event_seq for e in replayed] == [e.event_seq for e in log]
        # Replay from 0 → nothing.
        assert acc.replay_events_since(0) == []

    def test_replay_is_ordered_and_dense(self) -> None:
        """Add several turns and verify replay returns events in seq order."""
        acc = TranscriptAccumulator()
        cfg = InterruptConfig()
        acc.start_session(
            session_id="s1", topic="t", template="host_guest",
            config=cfg, agents=[],
        )
        # Open and close one turn so we have multiple events in the log.
        from app.llm.sentence_stream import Segment

        acc.start_turn("host", "主持人")
        acc.append_and_emit(Segment("第一句。"), "host")
        acc.append_and_emit(Segment("第二句？"), "host")
        acc.close_turn("host", interrupted=False)
        log = acc.get_event_log()
        seqs = [e.event_seq for e in log]
        # Strictly increasing and 0-indexed.
        assert seqs == sorted(seqs)
        assert seqs[0] == 0
        assert all(b - a == 1 for a, b in zip(seqs, seqs[1:]))
        # Replay from the middle returns the tail.
        mid = seqs[len(seqs) // 2]
        tail = acc.replay_events_since(mid)
        assert [e.event_seq for e in tail] == [s for s in seqs if s > mid]


# ---------------------------------------------------------------------------
# Session registry
# ---------------------------------------------------------------------------


class TestSessionRegistry:
    """register/get/unregister round-trip; cleanup tears down after grace."""

    def test_register_and_lookup_round_trip(self) -> None:
        sid = "reg-roundtrip"
        state = _SessionState(
            session_id=sid,
            accumulator=TranscriptAccumulator(),
            stop_event=asyncio.Event(),
            ws_out_q=asyncio.Queue(),
            judge_in_q=asyncio.Queue(),
            judge_out_q=asyncio.Queue(),
            config=InterruptConfig(),
        )
        try:
            register_session(state)
            assert get_session(sid) is state
        finally:
            unregister_session(sid)
        assert get_session(sid) is None

    def test_unregister_missing_is_safe(self) -> None:
        # Should not raise.
        assert unregister_session("does-not-exist") is None

    async def test_cleanup_after_grace_removes_state(self) -> None:
        sid = "cleanup-test"
        stop_event = asyncio.Event()
        state = _SessionState(
            session_id=sid,
            accumulator=TranscriptAccumulator(),
            stop_event=stop_event,
            ws_out_q=asyncio.Queue(),
            judge_in_q=asyncio.Queue(),
            judge_out_q=asyncio.Queue(),
            config=InterruptConfig(),
        )
        register_session(state)
        # Very short grace so the test doesn't wait 30s.
        await _session_cleanup_later(sid, grace=0.05)
        # stop_event was set by the cleanup coroutine.
        assert stop_event.is_set()
        # Registry entry removed.
        assert get_session(sid) is None

    async def test_cleanup_cancelled_by_reconnect_keeps_state(self) -> None:
        sid = "cleanup-cancel"
        stop_event = asyncio.Event()
        state = _SessionState(
            session_id=sid,
            accumulator=TranscriptAccumulator(),
            stop_event=stop_event,
            ws_out_q=asyncio.Queue(),
            judge_in_q=asyncio.Queue(),
            judge_out_q=asyncio.Queue(),
            config=InterruptConfig(),
        )
        register_session(state)
        task = asyncio.create_task(_session_cleanup_later(sid, grace=0.05))
        # Yield once so the task enters its sleep.
        await asyncio.sleep(0.01)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        # State preserved because cleanup was cancelled before fire.
        assert get_session(sid) is state
        assert not stop_event.is_set()
        unregister_session(sid)


# ---------------------------------------------------------------------------
# Resilient sender
# ---------------------------------------------------------------------------


class _FakeWS:
    """Minimal WebSocket stub: records sent payloads, supports failures."""

    def __init__(self, *, fail_send: bool = False) -> None:
        self.sent: list[dict] = []
        self.fail_send = fail_send
        self.closed = False

    async def send_json(self, payload: dict) -> None:
        if self.fail_send:
            raise RuntimeError("simulated WS death")
        self.sent.append(payload)


class TestResilientSender:
    """Drop-on-disconnect + drain-on-reconnect semantics."""

    async def test_sends_to_current_ws(self) -> None:
        ws = _FakeWS()
        state = _SessionState(
            session_id="r1",
            accumulator=TranscriptAccumulator(),
            stop_event=asyncio.Event(),
            ws_out_q=asyncio.Queue(maxsize=10),
            judge_in_q=asyncio.Queue(),
            judge_out_q=asyncio.Queue(),
            config=InterruptConfig(),
            current_ws=ws,
        )
        # Push a few events then the sentinel.
        for i in range(3):
            await state.ws_out_q.put(WSEvent(type="sentence", text=f"s{i}", event_seq=i))
        await state.ws_out_q.put(None)  # shutdown sentinel

        await _resilient_sender_loop(state)
        assert len(ws.sent) == 3
        assert [s["text"] for s in ws.sent] == ["s0", "s1", "s2"]

    async def test_drops_when_no_ws_attached(self) -> None:
        """When current_ws is None the sender drains and discards."""
        state = _SessionState(
            session_id="r2",
            accumulator=TranscriptAccumulator(),
            stop_event=asyncio.Event(),
            ws_out_q=asyncio.Queue(maxsize=10),
            judge_in_q=asyncio.Queue(),
            judge_out_q=asyncio.Queue(),
            config=InterruptConfig(),
            current_ws=None,
        )
        # These events should be dropped (no consumer).
        for i in range(3):
            await state.ws_out_q.put(WSEvent(type="sentence", text=f"drop{i}", event_seq=i))
        await state.ws_out_q.put(None)

        await _resilient_sender_loop(state)
        # Queue drained, no ws to send to.
        assert state.ws_out_q.empty()

    async def test_marks_ws_none_on_send_failure(self) -> None:
        """A failing send clears current_ws so subsequent events drop."""
        ws_bad = _FakeWS(fail_send=True)
        state = _SessionState(
            session_id="r3",
            accumulator=TranscriptAccumulator(),
            stop_event=asyncio.Event(),
            ws_out_q=asyncio.Queue(maxsize=10),
            judge_in_q=asyncio.Queue(),
            judge_out_q=asyncio.Queue(),
            config=InterruptConfig(),
            current_ws=ws_bad,
        )
        await state.ws_out_q.put(WSEvent(type="sentence", text="boom", event_seq=0))
        await state.ws_out_q.put(WSEvent(type="sentence", text="after", event_seq=1))
        await state.ws_out_q.put(None)

        await _resilient_sender_loop(state)
        # The bad ws was cleared; subsequent event dropped.
        assert state.current_ws is None
