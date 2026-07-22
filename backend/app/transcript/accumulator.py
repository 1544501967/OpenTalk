"""Single-source transcript accumulator + WS event factory (plan §4.4, §5 P1.6).

The accumulator is the **only** place that allocates ``event_seq`` numbers
or mutates the in-memory :class:`SessionTranscript`. Every WebSocket event
the Dispatcher pushes to clients is derived here — Dispatcher code never
builds a ``WSEvent`` by hand (plan §4.4 "单一事件源原则").

Atomicity guarantee (plan P1.6)
------------------------------
Each public mutating method follows stage-then-commit:

1. **Validate** preconditions (raise before any state change).
2. **Stage** the new state in local variables + tentatively reserve the
   next ``event_seq``.
3. **Commit**: mutate ``self.transcript`` and advance ``committed_seq``.

The :meth:`_atomic` context manager snapshots the transcript + counters
before stage 2 and restores them on exception. A failure between stages
thus leaves ``event_seq`` / ``committed_seq`` unchanged (no seq leak) and
the transcript untouched — verified in ``tests/test_transcript.py``.

seq accounting
--------------
* ``event_seq`` — high-water mark of every event ever emitted (ints from 0).
* ``committed_seq`` — high-water mark of every event that survived to
  commit. After any successful call the two are equal; mid-method they
  can diverge, which is exactly what rollback closes back up.
"""

from __future__ import annotations

import logging
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from typing import Any, Iterator, Optional

from app.config import InterruptConfig
from app.llm.sentence_stream import Segment
from app.transcript.schema import (
    AgentRecord,
    Interruption,
    Message,
    Metrics,
    MsgSegment,
    SessionTranscript,
)

logger = logging.getLogger("opentalk.transcript")


# ---------------------------------------------------------------------------
# WSEvent
# ---------------------------------------------------------------------------


@dataclass
class WSEvent:
    """One server→client WebSocket event (plan §4.3).

    All fields beyond ``type`` are optional; :meth:`to_dict` drops ``None``
    so the on-the-wire JSON only carries the fields relevant to the event
    type. The ``type`` literals match plan §4.3 exactly:

    * ``session_started`` — session_id, agents
    * ``turn_started``    — speaker, role
    * ``sentence``        — speaker, segment_order, text, event_seq
    * ``interruption``    — by, target, at_message, at_segment, reason
    * ``turn_ended``      — speaker, interrupted, dropped_segments
    * ``session_ended``   — session_id, transcript_url
    * ``error``           — code, message
    """

    type: str
    # Common fields — keep alphabetical for deterministic test output.
    at_message: Optional[str] = None
    at_segment: Optional[int] = None
    by: Optional[str] = None
    code: Optional[str] = None
    dropped_segments: Optional[int] = None
    event_seq: Optional[int] = None
    interrupted: Optional[bool] = None
    message: Optional[str] = None
    reason: Optional[str] = None
    role: Optional[str] = None
    segment_order: Optional[int] = None
    session_id: Optional[str] = None
    speaker: Optional[str] = None
    target: Optional[str] = None
    text: Optional[str] = None
    transcript_url: Optional[str] = None
    # Free-form bag for fields that don't deserve a typed slot (e.g. agents
    # on session_started). Tests use ``to_dict`` output, so anything stashed
    # here is serialized as-is.
    extra: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-ready dict, omitting ``None`` values.

        ``extra`` is merged in last so callers can override / extend the
        typed fields when needed.
        """
        payload: dict[str, Any] = {"type": self.type}
        for k, v in asdict(self).items():
            if k in ("type", "extra"):
                continue
            if v is None:
                continue
            payload[k] = v
        for k, v in self.extra.items():
            payload.setdefault(k, v)
        return payload


# ---------------------------------------------------------------------------
# TranscriptAccumulator
# ---------------------------------------------------------------------------


class TranscriptAccumulator:
    """Single event source for a session.

    Construct one per session, then drive it through the lifecycle:

    1. :meth:`start_session`
    2. :meth:`start_turn` / :meth:`append_and_emit` (repeat) /
       :meth:`mark_interruption` (optional) / :meth:`close_turn`
    3. :meth:`finalize`

    Each method returns the :class:`WSEvent` the Dispatcher should push to
    clients. The Dispatcher never constructs ``WSEvent`` itself.
    """

    def __init__(self, *, time_fn=time.monotonic) -> None:
        # ``transcript`` is None until start_session; guards in the lifecycle
        # methods enforce ordering.
        self.transcript: Optional[SessionTranscript] = None
        self.event_seq: int = -1  # First reservation yields 0.
        self.committed_seq: int = -1
        self._current_message: Optional[Message] = None
        self._message_counter: int = 0
        self._interruption_counter: int = 0
        self._started_at: Optional[float] = None
        # P3.3 reconnect: append-only log of every committed WSEvent. The
        # session registry reads this on reconnect to replay events the
        # client missed while disconnected (``event_seq > last_event_seq``).
        # Kept *outside* the atomic rollback window: we only append after
        # the atomic block exits successfully, so a rolled-back call never
        # leaves a phantom entry.
        self._event_log: list[WSEvent] = []
        # Injectable clock — tests pass a controllable fake. Defaults to
        # ``time.monotonic`` per the rest of the codebase.
        self._time_fn = time_fn

    # ------------------------------------------------------------------
    # Atomicity helper
    # ------------------------------------------------------------------
    @contextmanager
    def _atomic(self) -> Iterator[None]:
        """Snapshot mutable state; rollback on any exception.

        Snapshots the whole transcript (deep copy), both sequence counters,
        the current-message pointer, and the message / interruption
        counters. On exception every slot is restored, so a mid-method
        failure cannot leak a half-allocated ``event_seq`` or leave a
        dangling partial :class:`Message`.
        """
        t_snapshot = (
            self.transcript.model_copy(deep=True) if self.transcript is not None else None
        )
        seq_snapshot = self.event_seq
        committed_snapshot = self.committed_seq
        current_id_snapshot = self._current_message.id if self._current_message else None
        msg_counter_snapshot = self._message_counter
        intr_counter_snapshot = self._interruption_counter

        try:
            yield
        except BaseException:
            self.transcript = t_snapshot
            self.event_seq = seq_snapshot
            self.committed_seq = committed_snapshot
            self._message_counter = msg_counter_snapshot
            self._interruption_counter = intr_counter_snapshot
            # Rebind ``_current_message`` to the *restored* transcript's
            # last message if it was open pre-failure.
            self._current_message = None
            if current_id_snapshot is not None and self.transcript is not None:
                for m in self.transcript.messages:
                    if m.id == current_id_snapshot:
                        self._current_message = m
                        break
            logger.warning(
                "accumulator rollback: event_seq=%d committed_seq=%d restored",
                seq_snapshot,
                committed_snapshot,
            )
            raise

    def _reserve_seq(self) -> int:
        """Tentatively allocate the next ``event_seq`` (rollback-able)."""
        self.event_seq += 1
        return self.event_seq

    def _require_session(self) -> SessionTranscript:
        if self.transcript is None:
            raise RuntimeError("no active session; call start_session first")
        return self.transcript

    def _require_current_message(self) -> Message:
        if self._current_message is None:
            raise RuntimeError("no active message; call start_turn first")
        return self._current_message

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------
    def start_session(
        self,
        session_id: str,
        topic: str,
        template: str,
        config: InterruptConfig,
        agents: list[AgentRecord],
    ) -> WSEvent:
        """Open the session. Returns the ``session_started`` event.

        ``agents`` is the persistable snapshot — the caller converts the
        runtime :class:`app.agents.agent.Agent` dataclass list via
        :meth:`agent_records_from_agents` (or by hand).
        """
        with self._atomic():
            if self.transcript is not None:
                raise RuntimeError(
                    f"start_session called twice (existing session_id={self.transcript.session_id})"
                )
            new_seq = self._reserve_seq()
            self.transcript = SessionTranscript(
                session_id=session_id,
                topic=topic,
                template=template,
                config=config,
                agents=list(agents),
            )
            self._started_at = self._time_fn()
            self.event_seq = new_seq
            self.committed_seq = new_seq
            evt = WSEvent(
                type="session_started",
                session_id=session_id,
                event_seq=new_seq,
                extra={
                    "topic": topic,
                    "template": template,
                    "agents": [a.model_dump(mode="json") for a in agents],
                },
            )
        self._event_log.append(evt)
        return evt

    def start_turn(self, speaker: str, role: str) -> WSEvent:
        """Begin a new :class:`Message` owned by ``speaker``."""
        with self._atomic():
            t = self._require_session()
            if self._current_message is not None:
                raise RuntimeError(
                    f"start_turn called with an open message ({self._current_message.id}); "
                    "call close_turn first"
                )
            new_seq = self._reserve_seq()
            self._message_counter += 1
            msg_id = f"m{self._message_counter}"
            msg = Message(
                id=msg_id,
                speaker=speaker,
                role=role,
                content="",
                timestamp=self._time_fn(),
            )
            t.messages.append(msg)
            self._current_message = msg
            self.event_seq = new_seq
            self.committed_seq = new_seq
            evt = WSEvent(
                type="turn_started",
                speaker=speaker,
                role=role,
                event_seq=new_seq,
                extra={"message_id": msg_id},
            )
        self._event_log.append(evt)
        return evt

    def append_and_emit(
        self,
        segment: Segment,
        speaker: str,
        *,
        is_candidate_point: bool = False,
        config_version: int = 1,
    ) -> WSEvent:
        """Append ``segment`` to the current message; return ``sentence`` event.

        This is the segment-boundary hot path called by the Dispatcher
        (plan P1.4). Atomicity: the segment is appended and ``event_seq``
        advanced only if WSEvent construction succeeds — otherwise the
        snapshot is rolled back.
        """
        with self._atomic():
            msg = self._require_current_message()
            # Speaker sanity — caller can't change speakers mid-turn.
            if msg.speaker != speaker:
                raise RuntimeError(
                    f"append_and_emit speaker mismatch: message={msg.speaker!r} arg={speaker!r}"
                )
            new_seq = self._reserve_seq()
            order = len(msg.segments)
            rec = MsgSegment(
                order=order,
                text=segment.text,
                is_candidate_point=is_candidate_point,
                event_seq=new_seq,
                config_version=config_version,
                forced_split=segment.forced_split,
            )
            # All fallible work is done; commit.
            msg.segments.append(rec)
            msg.content += rec.text
            self.event_seq = new_seq
            self.committed_seq = new_seq
            evt = WSEvent(
                type="sentence",
                speaker=speaker,
                segment_order=order,
                text=rec.text,
                event_seq=new_seq,
                extra={
                    "is_candidate_point": is_candidate_point,
                    "config_version": config_version,
                    "forced_split": segment.forced_split,
                },
            )
        self._event_log.append(evt)
        return evt

    def mark_interruption(
        self,
        by: str,
        target: str,
        at_message: str,
        at_segment: int,
        reason: str,
        *,
        rule_matched: str = "",
        judge_raw_output: str = "",
        judge_latency_ms: float = 0.0,
    ) -> WSEvent:
        """Record an :class:`Interruption`; return the ``interruption`` event.

        Does **not** mutate the current message (that's :meth:`close_turn`'s
        job) — it only appends to ``interruptions``.
        """
        with self._atomic():
            t = self._require_session()
            new_seq = self._reserve_seq()
            self._interruption_counter += 1
            intr = Interruption(
                id=f"i{self._interruption_counter}",
                by=by,
                target=target,
                at_message=at_message,
                at_segment=at_segment,
                reason=reason,
                rule_matched=rule_matched,
                judge_raw_output=judge_raw_output,
                judge_latency_ms=judge_latency_ms,
            )
            t.interruptions.append(intr)
            self.event_seq = new_seq
            self.committed_seq = new_seq
            evt = WSEvent(
                type="interruption",
                by=by,
                target=target,
                at_message=at_message,
                at_segment=at_segment,
                reason=reason,
                event_seq=new_seq,
                extra={
                    "id": intr.id,
                    "rule_matched": rule_matched,
                    "judge_raw_output": judge_raw_output,
                    "judge_latency_ms": judge_latency_ms,
                },
            )
        self._event_log.append(evt)
        return evt

    def close_turn(
        self,
        speaker: str,
        *,
        interrupted: bool,
        interrupted_after_segment: Optional[int] = None,
        dropped_segments: int = 0,
        dropped_tail: str = "",
    ) -> WSEvent:
        """Close the current message; return ``turn_ended``.

        Marks the message's terminal fields (``interrupted`` /
        ``interrupted_after_segment`` / ``dropped_segments`` /
        ``dropped_tail``) and clears the current-message pointer so the
        next :meth:`start_turn` can open a fresh one.
        """
        with self._atomic():
            self._require_session()
            msg = self._require_current_message()
            if msg.speaker != speaker:
                raise RuntimeError(
                    f"close_turn speaker mismatch: message={msg.speaker!r} arg={speaker!r}"
                )
            new_seq = self._reserve_seq()
            msg.interrupted = interrupted
            msg.interrupted_after_segment = interrupted_after_segment
            msg.dropped_segments = dropped_segments
            msg.dropped_tail = dropped_tail
            self._current_message = None
            self.event_seq = new_seq
            self.committed_seq = new_seq
            evt = WSEvent(
                type="turn_ended",
                speaker=speaker,
                interrupted=interrupted,
                dropped_segments=dropped_segments,
                event_seq=new_seq,
                extra={
                    "message_id": msg.id,
                    "interrupted_after_segment": interrupted_after_segment,
                },
            )
        self._event_log.append(evt)
        return evt

    def finalize(self, transcript_url: str) -> WSEvent:
        """Compute metrics, freeze the transcript, return ``session_ended``."""
        with self._atomic():
            t = self._require_session()
            if self._current_message is not None:
                raise RuntimeError(
                    f"finalize called with an open message ({self._current_message.id}); "
                    "call close_turn first"
                )
            new_seq = self._reserve_seq()
            # Metrics computation.
            total_msgs = len(t.messages)
            total_segs = sum(len(m.segments) for m in t.messages)
            avg = (total_segs / total_msgs) if total_msgs else 0.0
            duration = 0.0
            if self._started_at is not None:
                duration = max(0.0, self._time_fn() - self._started_at)
            t.metrics = Metrics(
                total_interruptions=len(t.interruptions),
                avg_segments_per_turn=avg,
                duration_seconds=duration,
            )
            self.event_seq = new_seq
            self.committed_seq = new_seq
            evt = WSEvent(
                type="session_ended",
                session_id=t.session_id,
                transcript_url=transcript_url,
                event_seq=new_seq,
                extra={"metrics": t.metrics.model_dump(mode="json")},
            )
        self._event_log.append(evt)
        return evt

    # ------------------------------------------------------------------
    # Read access
    # ------------------------------------------------------------------
    def get_transcript(self) -> SessionTranscript:
        """Return the current transcript (raises if start_session not called)."""
        return self._require_session()

    def get_event_log(self) -> list[WSEvent]:
        """P3.3 reconnect support: snapshot of every committed WSEvent.

        Returns a shallow copy so the caller can iterate without worrying
        about concurrent appends from the dispatcher.
        """
        return list(self._event_log)

    def replay_events_since(self, last_event_seq: int) -> list[WSEvent]:
        """Return every committed event with ``event_seq > last_event_seq``.

        Used by the WS route's reconnect handler to fill the gap while the
        client was disconnected. ``last_event_seq=-1`` replays everything
        (including the ``event_seq == 0`` ``session_started`` event).
        """
        if last_event_seq is None:
            last_event_seq = -1
        # NOTE: do NOT use ``or`` here — ``event_seq == 0`` is falsy and
        # would be coerced to ``-1``, dropping the session_started event.
        result: list[WSEvent] = []
        for e in self._event_log:
            seq = e.event_seq if e.event_seq is not None else -1
            if seq > last_event_seq:
                result.append(e)
        return result


def agent_records_from_agents(agents: list[Any]) -> list[AgentRecord]:
    """Best-effort conversion from runtime :class:`Agent` dataclasses to
    persistable :class:`AgentRecord` items.

    Decoupled from the :class:`Agent` class so this module does not import
    ``app.agents`` (and the runtime class can keep evolving). Accepts any
    object exposing the five fields by attribute.
    """
    records: list[AgentRecord] = []
    for a in agents:
        records.append(
            AgentRecord(
                id=a.id,
                role=a.role,
                persona=a.persona,
                stance=a.stance,
                interrupt_tendency=a.interrupt_tendency,
            )
        )
    return records


__all__ = [
    "WSEvent",
    "TranscriptAccumulator",
    "agent_records_from_agents",
]
