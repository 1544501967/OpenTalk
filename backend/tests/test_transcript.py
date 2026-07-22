"""Tests for ``app.transcript.*`` (plan §5 P1.6).

Coverage map (mirrors the plan's acceptance criteria):

* Schema validation — every emitted transcript validates against
  ``transcript.schema.json`` (production + debug views).
* ``event_seq`` monotonicity — collected seqs across the full session are
  exactly ``range(0, n_events)`` with no gaps (plan §4.4 reconnect
  contract).
* jq-style field extraction (AC4 subset) — speaker / content / segments /
  interrupted are reachable via plain ``json.loads`` + dict walk.
* Production / debug field difference matches plan §4.4.1.
* Atomic rollback — simulated mid-method failure leaves ``event_seq``,
  ``committed_seq``, and the in-memory transcript unchanged, and the next
  successful call uses the seq the failed call would have used.
* HTTP endpoint ``GET /api/transcripts/{session_id}`` — production view
  served by default, debug gated by ``OPEN_TALK_DEV=1``.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from fastapi.testclient import TestClient

from app.config import InterruptConfig
from app.llm.sentence_stream import Segment
from app.main import app
from app.transcript import accumulator as accumulator_module
from app.transcript.accumulator import (
    TranscriptAccumulator,
    WSEvent,
    agent_records_from_agents,
)
from app.transcript.exporter import SCHEMA_PATH, export
from app.transcript.schema import AgentRecord, SessionTranscript


# ---------------------------------------------------------------------------
# Fixtures & helpers
# ---------------------------------------------------------------------------


def _records() -> list[AgentRecord]:
    return [
        AgentRecord(
            id="host",
            role="主持人",
            persona="p-host",
            stance="s-host",
            interrupt_tendency=0.6,
        ),
        AgentRecord(
            id="guest",
            role="嘉宾",
            persona="p-guest",
            stance="s-guest",
            interrupt_tendency=0.4,
        ),
    ]


def _drive_full_session(acc: TranscriptAccumulator) -> list[WSEvent]:
    """Drive a representative session lifecycle; return every emitted WSEvent.

    Sequence (mirrors the spec example):

    * start_session
    * start_turn(host) → append x3 → mark_interruption → close_turn(interrupted)
    * start_turn(guest) → append x2 → close_turn
    * finalize
    """
    events: list[WSEvent] = []
    events.append(
        acc.start_session(
            session_id="sess-1",
            topic="远程办公是否降低创造力",
            template="host_guest",
            config=InterruptConfig(),
            agents=_records(),
        )
    )
    events.append(acc.start_turn("host", "主持人"))
    events.append(acc.append_and_emit(Segment("大家好。"), "host"))
    events.append(
        acc.append_and_emit(
            Segment("今天聊远程办公。"),
            "host",
            is_candidate_point=True,
            config_version=1,
        )
    )
    events.append(
        acc.append_and_emit(Segment("你怎么看？"), "host", is_candidate_point=True)
    )
    events.append(
        acc.mark_interruption(
            by="guest",
            target="host",
            at_message="m1",
            at_segment=2,
            reason="嘉宾想插话回应",
            rule_matched="question_mark",
            judge_raw_output='{"interrupt": true, "reason": "..."}',
            judge_latency_ms=318.4,
        )
    )
    events.append(
        acc.close_turn(
            "host",
            interrupted=True,
            interrupted_after_segment=2,
            dropped_segments=0,
            dropped_tail="",
        )
    )
    events.append(acc.start_turn("guest", "嘉宾"))
    events.append(acc.append_and_emit(Segment("我不同意。"), "guest"))
    events.append(acc.append_and_emit(Segment("因为数据不支持。"), "guest"))
    events.append(acc.close_turn("guest", interrupted=False))
    events.append(acc.finalize("/api/transcripts/sess-1.json"))
    return events


def _load_schema() -> dict[str, Any]:
    with SCHEMA_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Schema sanity
# ---------------------------------------------------------------------------


def test_schema_file_exists_and_is_valid_json() -> None:
    """``transcript.schema.json`` exists next to schema.py and parses cleanly."""
    schema = _load_schema()
    assert schema["title"] == "SessionTranscript"
    # Required top-level fields per plan §4.4.
    for field in ("session_id", "topic", "template", "config"):
        assert field in schema["required"]
    # Debug-only fields must be optional in the schema (plan §4.4.1).
    msg_def = schema["$defs"]["Message"]
    for f in ("dropped_tail",):
        assert f in msg_def["properties"]
        assert f not in msg_def.get("required", [])
    intr_def = schema["$defs"]["Interruption"]
    for f in ("rule_matched", "judge_raw_output", "judge_latency_ms"):
        assert f in intr_def["properties"]
        assert f not in intr_def.get("required", [])


def test_schema_matches_pydantic_model() -> None:
    """The JSON file matches ``SessionTranscript.model_json_schema()`` exactly."""
    on_disk = _load_schema()
    generated = SessionTranscript.model_json_schema()
    assert on_disk == generated


# ---------------------------------------------------------------------------
# Accumulator lifecycle + event_seq monotonicity
# ---------------------------------------------------------------------------


def test_full_session_emits_monotonic_event_seq_without_gaps() -> None:
    """Every emitted event carries a unique ``event_seq`` == its position.

    The collected seqs must equal ``range(len(events))`` — no gaps, no
    duplicates. This is the reconnect contract from plan §4.4.
    """
    acc = TranscriptAccumulator()
    events = _drive_full_session(acc)

    seqs = [e.event_seq for e in events]
    assert seqs == list(range(len(events)))

    # The accumulator counters converge after the session ends.
    assert acc.event_seq == len(events) - 1
    assert acc.committed_seq == acc.event_seq


def test_segment_event_seq_is_monotonic_across_turns() -> None:
    """Segment-level ``event_seq`` (the one stored in the transcript) is the
    authoritative monotonic id — it skips non-segment events but never
    repeats."""
    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    transcript = acc.get_transcript()
    seg_seqs = [s.event_seq for m in transcript.messages for s in m.segments]
    # Strictly increasing across the whole session and no duplicates.
    assert seg_seqs == sorted(seg_seqs)
    assert len(seg_seqs) == len(set(seg_seqs))


def test_lifecycle_methods_enforce_ordering() -> None:
    """Calling lifecycle methods out of order raises and changes nothing."""
    acc = TranscriptAccumulator()
    # append before start_session
    with pytest.raises(RuntimeError):
        acc.append_and_emit(Segment("x"), "host")
    # start_turn before start_session
    with pytest.raises(RuntimeError):
        acc.start_turn("host", "主持人")
    # finalize before start_session
    with pytest.raises(RuntimeError):
        acc.finalize("/x")
    # mark_interruption before start_session
    with pytest.raises(RuntimeError):
        acc.mark_interruption("a", "b", "m1", 0, "r")
    # close_turn before start_session
    with pytest.raises(RuntimeError):
        acc.close_turn("host", interrupted=False)

    # State is untouched.
    assert acc.transcript is None
    assert acc.event_seq == -1
    assert acc.committed_seq == -1


def test_start_session_rejects_double_start() -> None:
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    with pytest.raises(RuntimeError, match="twice"):
        acc.start_session("s2", "t", "host_guest", InterruptConfig(), _records())


def test_start_turn_rejects_open_message() -> None:
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    acc.start_turn("host", "主持人")
    with pytest.raises(RuntimeError, match="open message"):
        acc.start_turn("guest", "嘉宾")


def test_append_and_emit_rejects_speaker_mismatch() -> None:
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    acc.start_turn("host", "主持人")
    with pytest.raises(RuntimeError, match="speaker mismatch"):
        acc.append_and_emit(Segment("x"), "guest")


def test_finalize_rejects_open_message() -> None:
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    acc.start_turn("host", "主持人")
    with pytest.raises(RuntimeError, match="open message"):
        acc.finalize("/x")


# ---------------------------------------------------------------------------
# WSEvent.to_dict
# ---------------------------------------------------------------------------


def test_ws_event_to_dict_omits_none_and_keeps_extra() -> None:
    ev = WSEvent(type="sentence", speaker="host", segment_order=0, text="hi", event_seq=2)
    payload = ev.to_dict()
    assert payload == {
        "type": "sentence",
        "speaker": "host",
        "segment_order": 0,
        "text": "hi",
        "event_seq": 2,
    }

    # Extra bag.
    ev2 = WSEvent(type="session_started", session_id="s1", extra={"agents": [{"id": "host"}]})
    assert ev2.to_dict()["agents"] == [{"id": "host"}]


def test_ws_event_from_real_session_has_correct_types() -> None:
    acc = TranscriptAccumulator()
    events = _drive_full_session(acc)
    # Multiple events share a type (two turn_started, two turn_ended, five
    # sentence) — group them so assertions can target specific occurrences.
    by_type: dict[str, list[WSEvent]] = {}
    for e in events:
        by_type.setdefault(e.type, []).append(e)

    session_starts = by_type["session_started"]
    turn_starts = by_type["turn_started"]
    sentences = by_type["sentence"]
    interruptions = by_type["interruption"]
    turn_ends = by_type["turn_ended"]
    session_ends = by_type["session_ended"]

    assert session_starts[0].session_id == "sess-1"
    # First turn_started is the host; the second is the guest.
    assert turn_starts[0].speaker == "host"
    assert turn_starts[1].speaker == "guest"
    assert all(s.text is not None for s in sentences)
    assert interruptions[0].by == "guest"
    assert interruptions[0].target == "host"
    # First turn (host) was interrupted; second (guest) was not.
    assert turn_ends[0].interrupted is True
    assert turn_ends[1].interrupted is False
    assert session_ends[0].transcript_url.endswith(".json")


# ---------------------------------------------------------------------------
# Atomic rollback
# ---------------------------------------------------------------------------


def test_rollback_on_ws_event_construction_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If WSEvent construction raises mid-``append_and_emit``:

    * ``event_seq`` / ``committed_seq`` are unchanged.
    * The current message has no extra segment.
    * The next successful call uses the seq the failed call would have used.
    """
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    acc.start_turn("host", "主持人")
    acc.append_and_emit(Segment("first."), "host")  # seq=2

    seq_before = acc.event_seq
    committed_before = acc.committed_seq
    seg_count_before = len(acc._current_message.segments)  # type: ignore[union-attr]
    content_before = acc._current_message.content  # type: ignore[union-attr]

    # Inject a one-shot failure into WSEvent construction.
    real_init = WSEvent.__init__
    calls = {"n": 0}

    def failing_init(self, **kwargs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("simulated mid-method failure")
        return real_init(self, **kwargs)

    monkeypatch.setattr(WSEvent, "__init__", failing_init)

    with pytest.raises(RuntimeError, match="simulated"):
        acc.append_and_emit(Segment("boom."), "host")

    # Rollback restored everything.
    assert acc.event_seq == seq_before
    assert acc.committed_seq == committed_before
    assert len(acc._current_message.segments) == seg_count_before  # type: ignore[union-attr]
    assert acc._current_message.content == content_before  # type: ignore[union-attr]

    # Undo patch; next call should re-use seq+1.
    monkeypatch.undo()
    ev = acc.append_and_emit(Segment("second."), "host")
    assert ev.event_seq == seq_before + 1
    assert acc.event_seq == seq_before + 1
    assert acc.committed_seq == seq_before + 1


def test_rollback_on_msg_segment_construction_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failure before WSEvent construction also rolls back cleanly."""
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    acc.start_turn("host", "主持人")

    seq_before = acc.event_seq
    committed_before = acc.committed_seq

    from app.transcript.accumulator import MsgSegment  # local import for patching

    real_init = MsgSegment.__init__

    def failing_init(self, **kwargs):  # type: ignore[no-untyped-def]
        raise RuntimeError("MsgSegment boom")

    monkeypatch.setattr(MsgSegment, "__init__", failing_init)

    with pytest.raises(RuntimeError, match="MsgSegment boom"):
        acc.append_and_emit(Segment("x"), "host")

    assert acc.event_seq == seq_before
    assert acc.committed_seq == committed_before
    # No half-built segment leaked into the message.
    assert len(acc._current_message.segments) == 0  # type: ignore[union-attr]


def test_pre_condition_failure_does_not_allocate_seq() -> None:
    """A pre-condition check that raises before any mutation must not bump seq."""
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    # No active message → append should raise in _require_current_message.
    seq_before = acc.event_seq
    with pytest.raises(RuntimeError):
        acc.append_and_emit(Segment("x"), "host")
    assert acc.event_seq == seq_before


# ---------------------------------------------------------------------------
# Exporter
# ---------------------------------------------------------------------------


def test_export_writes_both_views_and_validates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    acc = TranscriptAccumulator()
    _drive_full_session(acc)

    monkeypatch.chdir(tmp_path)
    prod_path = export(acc, view="production", out_dir=tmp_path / "transcripts")
    debug_path = export(acc, view="debug", out_dir=tmp_path / "transcripts")

    assert prod_path.name == "sess-1.json"
    assert debug_path.name == "sess-1.debug.json"
    assert prod_path.is_file()
    assert debug_path.is_file()

    schema = _load_schema()
    prod = json.loads(prod_path.read_text(encoding="utf-8"))
    debug = json.loads(debug_path.read_text(encoding="utf-8"))
    # Both views validate.
    jsonschema.validate(prod, schema)
    jsonschema.validate(debug, schema)


def test_export_creates_out_dir_if_missing(tmp_path: Path) -> None:
    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    target = tmp_path / "fresh" / "nested"
    p = export(acc, view="production", out_dir=target)
    assert p.is_file()
    assert p.parent == target


def test_export_unknown_view_raises(tmp_path: Path) -> None:
    acc = TranscriptAccumulator()
    acc.start_session("s1", "t", "host_guest", InterruptConfig(), _records())
    acc.start_turn("host", "主持人")
    acc.append_and_emit(Segment("hi."), "host")
    acc.close_turn("host", interrupted=False)
    acc.finalize("/x")
    with pytest.raises(ValueError, match="unknown view"):
        export(acc, view="redacted", out_dir=tmp_path)


def test_production_view_strips_debug_fields_only(tmp_path: Path) -> None:
    """Plan §4.4.1 field-set table enforced exactly."""
    acc = TranscriptAccumulator()
    _drive_full_session(acc)

    prod = json.loads(
        export(acc, view="production", out_dir=tmp_path).read_text(encoding="utf-8")
    )
    debug = json.loads(
        export(acc, view="debug", out_dir=tmp_path).read_text(encoding="utf-8")
    )

    # Message-level: dropped_tail is debug-only.
    for m in prod["messages"]:
        assert "dropped_tail" not in m
    assert any("dropped_tail" in m for m in debug["messages"])

    # Interruption-level: rule_matched, judge_raw_output, judge_latency_ms
    # are debug-only.
    for i in prod["interruptions"]:
        assert "rule_matched" not in i
        assert "judge_raw_output" not in i
        assert "judge_latency_ms" not in i
    debug_intr = debug["interruptions"][0]
    assert debug_intr["rule_matched"] == "question_mark"
    assert debug_intr["judge_raw_output"].startswith("{")
    assert debug_intr["judge_latency_ms"] == pytest.approx(318.4)


def test_debug_view_carries_all_segment_metadata(tmp_path: Path) -> None:
    """Debug view preserves is_candidate_point / event_seq / config_version / forced_split."""
    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    debug = json.loads(
        export(acc, view="debug", out_dir=tmp_path).read_text(encoding="utf-8")
    )
    m1 = debug["messages"][0]
    # Three segments in the first message; the middle one is a candidate.
    assert len(m1["segments"]) == 3
    cands = [s["is_candidate_point"] for s in m1["segments"]]
    assert cands == [False, True, True]
    # event_seq strictly increasing across messages.
    seg_seqs = [s["event_seq"] for m in debug["messages"] for s in m["segments"]]
    assert seg_seqs == sorted(seg_seqs)
    for m in debug["messages"]:
        for s in m["segments"]:
            assert s["config_version"] >= 1
            assert isinstance(s["forced_split"], bool)


# ---------------------------------------------------------------------------
# AC4 subset — jq-style field extraction
# ---------------------------------------------------------------------------


def test_extract_speaker_content_segments_interrupted() -> None:
    """Walk the production JSON to extract the AC4 subset via plain dict access.

    This mirrors how a downstream consumer (the TTS service, the front-end,
    or an offline analysis script) would read the transcript — the test
    passing means the schema is consumable without special tooling.
    """
    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    transcript_dict = acc.get_transcript().model_dump(mode="json")

    extracted = [
        {
            "speaker": m["speaker"],
            "content": m["content"],
            "segments": [s["text"] for s in m["segments"]],
            "interrupted": m["interrupted"],
        }
        for m in transcript_dict["messages"]
    ]
    assert len(extracted) == 2
    assert extracted[0]["speaker"] == "host"
    assert extracted[0]["interrupted"] is True
    assert extracted[1]["speaker"] == "guest"
    assert extracted[1]["interrupted"] is False
    # content is the concatenation of segment texts.
    for row in extracted:
        assert row["content"] == "".join(row["segments"])


# ---------------------------------------------------------------------------
# agent_records_from_agents helper
# ---------------------------------------------------------------------------


def test_agent_records_from_agents_drops_runtime_only_fields() -> None:
    """The helper carries only the persistable 5-field subset."""
    from app.agents.agent import Agent

    runtime_agents = [
        Agent(
            id="host",
            role="主持人",
            persona="p",
            stance="s",
            interrupt_tendency=0.5,
            main_model="gpt-x",
            temperature=0.7,
        ),
        Agent(
            id="guest",
            role="嘉宾",
            persona="p2",
            stance="s2",
            interrupt_tendency=0.4,
        ),
    ]
    records = agent_records_from_agents(runtime_agents)
    assert [r.id for r in records] == ["host", "guest"]
    # Records only carry the 5 persistable fields.
    dumped = records[0].model_dump()
    assert set(dumped.keys()) == {"id", "role", "persona", "stance", "interrupt_tendency"}


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def test_metrics_computed_at_finalize() -> None:
    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    m = acc.get_transcript().metrics
    # 1 interruption was marked.
    assert m.total_interruptions == 1
    # 5 total segments across 2 messages.
    assert m.avg_segments_per_turn == pytest.approx(2.5)
    assert m.duration_seconds >= 0.0


# ---------------------------------------------------------------------------
# HTTP endpoint — GET /api/transcripts/{session_id}
# ---------------------------------------------------------------------------


def _prepare_transcripts_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    transcripts = tmp_path / "transcripts"
    transcripts.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr("app.main.TRANSCRIPTS_DIR", transcripts)
    return transcripts


def test_endpoint_serves_production_view_by_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    transcripts = _prepare_transcripts_dir(monkeypatch, tmp_path)

    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    export(acc, view="production", out_dir=transcripts)
    export(acc, view="debug", out_dir=transcripts)

    # Ensure OPEN_TALK_DEV is unset.
    monkeypatch.delenv("OPEN_TALK_DEV", raising=False)

    client = TestClient(app)
    resp = client.get("/api/transcripts/sess-1")
    assert resp.status_code == 200
    body = resp.json()
    assert body["session_id"] == "sess-1"
    # Production view: dropped_tail must be absent.
    for m in body["messages"]:
        assert "dropped_tail" not in m


def test_endpoint_debug_query_rejected_without_dev_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    transcripts = _prepare_transcripts_dir(monkeypatch, tmp_path)
    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    export(acc, view="debug", out_dir=transcripts)

    monkeypatch.delenv("OPEN_TALK_DEV", raising=False)
    client = TestClient(app)
    resp = client.get("/api/transcripts/sess-1?debug=1")
    assert resp.status_code == 403


def test_endpoint_debug_query_allowed_with_dev_flag(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    transcripts = _prepare_transcripts_dir(monkeypatch, tmp_path)
    acc = TranscriptAccumulator()
    _drive_full_session(acc)
    export(acc, view="debug", out_dir=transcripts)

    monkeypatch.setenv("OPEN_TALK_DEV", "1")
    client = TestClient(app)
    resp = client.get("/api/transcripts/sess-1?debug=1")
    assert resp.status_code == 200
    body = resp.json()
    # Debug view: judge_raw_output present.
    assert any("judge_raw_output" in i for i in body["interruptions"])


def test_endpoint_404_for_missing_transcript(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _prepare_transcripts_dir(monkeypatch, tmp_path)
    monkeypatch.delenv("OPEN_TALK_DEV", raising=False)
    client = TestClient(app)
    resp = client.get("/api/transcripts/no-such-session")
    assert resp.status_code == 404


def test_endpoint_400_for_invalid_session_id(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _prepare_transcripts_dir(monkeypatch, tmp_path)
    monkeypatch.delenv("OPEN_TALK_DEV", raising=False)
    client = TestClient(app)
    # An id with characters outside the whitelist (``@``) is rejected with 400.
    resp = client.get("/api/transcripts/@invalid")
    assert resp.status_code == 400
    # A leading-dot / leading-underscore id (path-traversal vector) is also
    # rejected by the ``[A-Za-z0-9]`` anchor.
    resp2 = client.get("/api/transcripts/.hidden")
    assert resp2.status_code == 400
