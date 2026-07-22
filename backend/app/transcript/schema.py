"""Pydantic models for the session transcript JSON schema (plan §4.4, §5 P1.6).

The transcript is the single durable artifact produced by a session. Its shape
is governed by plan §4.4 + §4.4.1 and the naming table in plan §4.5; this
module is the authoritative definition in code.

Naming note
-----------
The Pydantic model describing a transcript-side agent is named
:class:`AgentRecord` to avoid a literal collision with the *runtime*
:class:`app.agents.agent.Agent` dataclass that lives in a sibling package.
``AgentRecord`` carries only the persistable subset of agent metadata
(``id`` / ``role`` / ``persona`` / ``stance`` / ``interrupt_tendency``).

Debug vs production fields (plan §4.4.1)
----------------------------------------
The schema itself contains **all** fields. The split into production /
debug views is enforced by :mod:`app.transcript.exporter`, which strips the
debug-only fields (``dropped_tail`` / ``rule_matched`` /
``judge_raw_output`` / ``judge_latency_ms``) when writing the production
file. Every debug-only field therefore has a default so the production
payload still validates against the same schema.
"""

from __future__ import annotations

from typing import Optional

from pydantic import BaseModel, Field

from app.config import InterruptConfig


# ---------------------------------------------------------------------------
# Sub-models
# ---------------------------------------------------------------------------


class AgentRecord(BaseModel):
    """Persistable snapshot of a session participant.

    Plan §4.5: ``interrupt_tendency`` is Judge-only metadata. We persist it
    in the transcript so offline analysis can correlate judge decisions with
    the per-agent bias — it is never consumed by the agent itself.
    """

    id: str = Field(..., description="Stable speaker id used in WS events.")
    role: str = Field(..., description="Human-readable role label (e.g. 主持人 / 嘉宾).")
    persona: str = Field(..., description="Full persona prompt text.")
    stance: str = Field(..., description="Concise stance summary on the topic.")
    interrupt_tendency: float = Field(
        ...,
        ge=0.0,
        le=1.0,
        description="Judge-side bias in [0, 1]; not part of the agent prompt.",
    )


class MsgSegment(BaseModel):
    """One segment within a :class:`Message`.

    Carries the metadata introduced in plan §4.4: ``is_candidate_point``
    (rule pre-filter marker), ``event_seq`` (monotonic event id used for
    reconnect alignment), ``config_version`` (snapshot of
    ``InterruptConfig.version`` at production time), and ``forced_split``
    inherited from the upstream :class:`app.llm.sentence_stream.Segment`.
    """

    order: int = Field(..., ge=0, description="0-indexed position within the parent message.")
    text: str = Field(..., description="The segment text (one sentence-ish span).")
    is_candidate_point: bool = Field(
        default=False,
        description="True if the rule pre-filter flagged this segment as an interruption candidate.",
    )
    event_seq: int = Field(
        ...,
        ge=0,
        description="Monotonic event sequence number (plan §4.4); unique across the whole session.",
    )
    config_version: int = Field(
        ...,
        ge=1,
        description="Snapshot of InterruptConfig.version when this segment was produced.",
    )
    forced_split: bool = Field(
        default=False,
        description="True if the segmenter's max-length / idle fallback cut the span.",
    )


class Message(BaseModel):
    """One speaker's turn, possibly interrupted mid-flight.

    ``content`` is the concatenation of all segment texts and is written by
    the accumulator — downstream consumers (jq, the front-end) can read a
    single string instead of joining segments themselves (plan AC4).
    """

    id: str = Field(..., description="Stable message id (e.g. 'm1', 'm2').")
    speaker: str = Field(..., description="Speaker id (matches AgentRecord.id).")
    role: str = Field(..., description="Speaker role label.")
    content: str = Field(default="", description="Concatenation of all segment texts.")
    segments: list[MsgSegment] = Field(
        default_factory=list,
        description="Ordered segment list; ``segments[i].order == i``.",
    )
    interrupted: bool = Field(default=False, description="True if the turn was cut off mid-flight.")
    interrupted_after_segment: Optional[int] = Field(
        default=None,
        ge=0,
        description="If interrupted, the ``order`` of the last committed segment before the cut.",
    )
    dropped_segments: int = Field(
        default=0,
        ge=0,
        description="How many in-flight segments were discarded due to interruption.",
    )
    dropped_tail: str = Field(
        default="",
        description="Debug-only: concatenated text of the dropped in-flight segments.",
    )
    timestamp: float = Field(
        ...,
        ge=0.0,
        description="Monotonic seconds at message creation (start_turn time).",
    )


class Interruption(BaseModel):
    """One ruled-then-judged interruption event."""

    id: str = Field(..., description="Stable interruption id (e.g. 'i1').")
    by: str = Field(..., description="Speaker id of the interrupter.")
    target: str = Field(..., description="Speaker id of the interrupted speaker.")
    at_message: str = Field(..., description="Message id during which the interruption fired.")
    at_segment: int = Field(..., ge=0, description="Segment ``order`` at which the interruption fired.")
    reason: str = Field(default="", description="Human-readable reason (from judge or rule).")
    rule_matched: str = Field(
        default="",
        description="Debug-only: name of the candidate rule that matched.",
    )
    judge_raw_output: str = Field(
        default="",
        description="Debug-only: raw LLM judge output string.",
    )
    judge_latency_ms: float = Field(
        default=0.0,
        ge=0.0,
        description="Debug-only: judge in-q to out-q wall-clock latency in milliseconds.",
    )


class Metrics(BaseModel):
    """Aggregate session metrics (plan §4.4). Computed at finalize time."""

    total_interruptions: int = Field(default=0, ge=0)
    avg_segments_per_turn: float = Field(default=0.0, ge=0.0)
    duration_seconds: float = Field(default=0.0, ge=0.0)


# ---------------------------------------------------------------------------
# Top-level transcript
# ---------------------------------------------------------------------------


class SessionTranscript(BaseModel):
    """The complete transcript of one session.

    The accumulator maintains a single instance in memory; the exporter
    serializes it to disk at session end. ``config`` is a snapshot of the
    :class:`InterruptConfig` at session start so offline analysis can
    reproduce the conditions under which judge decisions were made.
    """

    session_id: str
    topic: str
    template: str
    config: InterruptConfig
    agents: list[AgentRecord] = Field(default_factory=list)
    messages: list[Message] = Field(default_factory=list)
    interruptions: list[Interruption] = Field(default_factory=list)
    metrics: Metrics = Field(default_factory=Metrics)


__all__ = [
    "AgentRecord",
    "MsgSegment",
    "Message",
    "Interruption",
    "Metrics",
    "SessionTranscript",
]
