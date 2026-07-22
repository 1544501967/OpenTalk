"""Tests for ``scripts.eval_emergence`` (plan §2.1 AC1 / P3.2).

The LLM and the network are never touched:

* :func:`compute_emergence_report` is a pure function exercised directly with
  hand-built :class:`SessionRecord` lists.
* :func:`collect_one_session` accepts a ``ws_connect_fn`` injection hook so
  we feed it a fake WS client that emits scripted event sequences.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

import pytest

from scripts import eval_emergence
from scripts.emergence_metric import similarity
from scripts.eval_emergence import SessionRecord, compute_emergence_report


# ---------------------------------------------------------------------------
# Pure-function: compute_emergence_report
# ---------------------------------------------------------------------------


def _record(
    topic: str,
    template: str,
    messages: list[tuple[str, str]],
    interruptions: list[dict[str, Any]] | None = None,
    error: str | None = None,
) -> SessionRecord:
    return SessionRecord(
        topic=topic,
        template=template,
        messages=[{"speaker": s, "content": t} for s, t in messages],
        interruptions=interruptions or [],
        error=error,
    )


def test_report_three_distinct_transcripts_avg_diff_above_threshold() -> None:
    """Three very different transcripts → high avg_diff → AC1 met."""
    transcripts = [
        [("host", "今天我们聊聊远程办公对创造力的影响。"), ("guest", "我认为远程办公显著提升了创造力。")],
        [("host", "人工智能会取代程序员吗？这是当下最热的话题。"), ("guest", "短期内不会，长期看会重塑行业。")],
        [("host", "教育改革的核心在于评价体系的重塑。"), ("guest", "我从一线教学看到三个关键问题。")],
    ]
    sessions = [
        _record(
            "话题",
            "host_guest",
            transcripts[i],
            interruptions=[{"at_segment": i, "by": "guest", "target": "host"}],
        )
        for i in range(3)
    ]
    report = compute_emergence_report(
        topic="话题", template="host_guest", n_requested=3, sessions=sessions
    )

    assert report["topic"] == "话题"
    assert report["template"] == "host_guest"
    assert report["n_requested"] == 3
    assert report["n_completed"] == 3
    assert report["n_failed"] == 0
    # 3 sessions → 3 pairwise diffs.
    assert len(report["pairwise_diffs"]) == 3
    assert report["avg_diff"] is not None
    # All three transcripts are about completely different topics → AC1 (>0.30) holds.
    assert report["avg_diff"] > 0.30
    assert report["ac1_met"] is True


def test_report_identical_transcripts_avg_diff_zero() -> None:
    """Identical transcripts → 0 diff → AC1 not met."""
    identical = [("host", "同一句话"), ("guest", "另一句话")]
    sessions = [_record("话题", "host_guest", identical) for _ in range(3)]
    report = compute_emergence_report(
        topic="话题", template="host_guest", n_requested=3, sessions=sessions
    )
    assert report["pairwise_diffs"] == [0.0, 0.0, 0.0]
    assert report["avg_diff"] == 0.0
    assert report["ac1_met"] is False


def test_report_pairwise_diffs_match_similarity_directly() -> None:
    """Confirm we reuse :func:`emergence_metric.similarity` (1 − ratio)."""
    sessions = [
        _record("话题", "debate", [("pro", "AAAAAAAAAA"), ("con", "X")]),
        _record("话题", "debate", [("pro", "BBBBBBBBBB"), ("con", "Y")]),
    ]
    report = compute_emergence_report(
        topic="话题", template="debate", n_requested=2, sessions=sessions
    )
    expected = 1.0 - similarity(
        "pro: AAAAAAAAAA\ncon: X", "pro: BBBBBBBBBB\ncon: Y"
    )
    assert len(report["pairwise_diffs"]) == 1
    assert report["pairwise_diffs"][0] == pytest.approx(expected)


def test_report_interruption_count_distribution() -> None:
    sessions = [
        _record(
            "t",
            "host_guest",
            [("host", "a"), ("guest", "b")],
            interruptions=[
                {"at_segment": 1, "by": "guest", "target": "host"},
                {"at_segment": 2, "by": "host", "target": "guest"},
            ],
        ),
        _record(
            "t",
            "host_guest",
            [("host", "a"), ("guest", "b")],
            interruptions=[
                {"at_segment": 0, "by": "guest", "target": "host"},
            ],
        ),
        _record("t", "host_guest", [("host", "a"), ("guest", "b")]),
    ]
    report = compute_emergence_report(
        topic="t", template="host_guest", n_requested=3, sessions=sessions
    )
    assert report["interruption_counts"] == [2, 1, 0]
    assert report["interruption_count_mean"] == pytest.approx(1.0)
    # population variance of [2,1,0]: mean=1, var = ((1)^2+0+(-1)^2)/3 = 2/3
    assert report["interruption_count_variance"] == pytest.approx(2 / 3)


def test_report_interruption_timing_segments_aggregated_and_sorted() -> None:
    sessions = [
        _record(
            "t",
            "debate",
            [("pro", "x")],
            interruptions=[
                {"at_segment": 5, "by": "con", "target": "pro"},
                {"at_segment": 1, "by": "con", "target": "pro"},
            ],
        ),
        _record(
            "t",
            "debate",
            [("pro", "x")],
            interruptions=[
                {"at_segment": 1, "by": "con", "target": "pro"},
                {"at_segment": 3, "by": "pro", "target": "con"},
            ],
        ),
    ]
    report = compute_emergence_report(
        topic="t", template="debate", n_requested=2, sessions=sessions
    )
    # Aggregated counts: {"1": 2, "3": 1, "5": 1}, sorted by integer segment.
    assert report["interruption_timing_segments"] == {"1": 2, "3": 1, "5": 1}
    # Insertion order is ascending integer.
    keys = list(report["interruption_timing_segments"].keys())
    assert keys == ["1", "3", "5"]


def test_report_failed_sessions_excluded_from_metrics_but_counted() -> None:
    """Sessions with a hard ``error`` set are excluded from diff/interruption
    stats but still listed in the per-session summary."""
    sessions = [
        _record("t", "host_guest", [("host", "AAA"), ("guest", "BBB")]),
        _record(
            "t",
            "host_guest",
            [("host", "AAA"), ("guest", "BBB")],
            error="server_error: ws_protocol_error: bad template",
        ),
    ]
    # Reflect the production semantics: errored sessions have terminated_by='error'.
    sessions[1].terminated_by = "error"
    report = compute_emergence_report(
        topic="t", template="host_guest", n_requested=2, sessions=sessions
    )
    assert report["n_completed"] == 1
    assert report["n_failed"] == 1
    # Only 1 valid transcript → no pairs possible.
    assert report["pairwise_diffs"] == []
    assert report["avg_diff"] is None
    assert report["ac1_met"] is False
    # Per-session summary still lists the failed one with its error.
    assert len(report["sessions"]) == 2
    assert report["sessions"][1]["error"].startswith("server_error")


def test_report_budget_truncated_sessions_are_valid() -> None:
    """Budget-truncated sessions are NOT errors — they yield comparable
    partial transcripts and count toward emergence metrics (plan §2.1 AC1
    measurement is fundamentally about run-to-run variance under fixed
    conditions, so a fixed budget cutoff is part of the protocol)."""
    sessions = [
        _record(
            "t",
            "host_guest",
            [("host", "今天讨论远程办公的影响。"), ("guest", "我认为提升了创造力。")],
        ),
        _record(
            "t",
            "host_guest",
            [("host", "人工智能会取代程序员吗？"), ("guest", "短期内不会取代。")],
        ),
    ]
    for s in sessions:
        s.terminated_by = "budget"
    report = compute_emergence_report(
        topic="t", template="host_guest", n_requested=2, sessions=sessions
    )
    assert report["n_completed"] == 2
    assert report["n_failed"] == 0
    assert len(report["pairwise_diffs"]) == 1
    assert report["avg_diff"] is not None
    # Per-session summary surfaces the termination reason for transparency.
    assert all(item["terminated_by"] == "budget" for item in report["sessions"])


def test_report_single_session_has_no_pairwise_diffs() -> None:
    sessions = [_record("t", "host_guest", [("host", "AAA")])]
    report = compute_emergence_report(
        topic="t", template="host_guest", n_requested=1, sessions=sessions
    )
    assert report["pairwise_diffs"] == []
    assert report["avg_diff"] is None
    assert report["ac1_met"] is False


# ---------------------------------------------------------------------------
# slugify / build_report_path
# ---------------------------------------------------------------------------


def test_slugify_handles_chinese_and_punctuation() -> None:
    assert eval_emergence.slugify("AI 会取代程序员吗？") == "AI"
    assert eval_emergence.slugify("hello world!") == "hello-world"
    assert eval_emergence.slugify("   ") == "topic"


def test_build_report_path_format(tmp_path) -> None:
    p = eval_emergence.build_report_path("hello world", tmp_path, timestamp="20240101T000000Z")
    assert p.name == "emergence-hello-world-20240101T000000Z.json"
    assert p.parent == tmp_path


def test_write_report_round_trip(tmp_path) -> None:
    report = {"topic": "t", "n_requested": 3, "pairwise_diffs": [0.5]}
    out = eval_emergence.write_report(report, tmp_path / "sub" / "out.json")
    assert out.is_file()
    loaded = json.loads(out.read_text(encoding="utf-8"))
    assert loaded == report


# ---------------------------------------------------------------------------
# collect_one_session with mocked WS client
# ---------------------------------------------------------------------------


class _FakeWebSocket:
    """Fake WS client. Holds a queue of frames to emit and records sends.

    Construct with a list of dicts (events) or raw JSON strings. The fake
    yields them in order on ``recv``; if the queue runs out without a
    ``session_ended`` frame, ``recv`` raises ``asyncio.TimeoutError``-style
    behavior is the caller's problem (we just stop).
    """

    def __init__(self, frames: list[Any]) -> None:
        self._frames = list(frames)
        self.sent: list[str] = []
        self._closed = False

    async def send(self, data: str) -> None:
        self.sent.append(data)

    async def recv(self) -> str:
        if not self._frames:
            raise asyncio.TimeoutError("no more frames")
        frame = self._frames.pop(0)
        if isinstance(frame, str):
            return frame
        return json.dumps(frame)

    async def close(self) -> None:
        self._closed = True

    async def __aenter__(self) -> "_FakeWebSocket":
        return self

    async def __aexit__(self, *exc) -> None:
        self._closed = True


def _fake_connect_factory(frames_per_session: list[list[Any]]):
    """Return a ``ws_connect_fn`` that yields one fake WS per call, pulling
    from a shared list (mutated in order)."""
    queue = list(frames_per_session)

    @asynccontextmanager
    async def _connect(url: str) -> AsyncIterator[_FakeWebSocket]:
        assert queue, "more sessions requested than frames provided"
        frames = queue.pop(0)
        ws = _FakeWebSocket(frames)
        yield ws

    return _connect


async def test_collect_one_session_happy_path() -> None:
    """A clean session → record with messages + interruptions, error None."""
    frames = [
        {"type": "session_started", "session_id": "s1"},
        {"type": "turn_started", "speaker": "host"},
        {"type": "sentence", "speaker": "host", "text": "你好"},
        {"type": "interruption", "by": "guest", "target": "host", "at_segment": 1, "reason": "r"},
        {"type": "sentence", "speaker": "guest", "text": "我想补充"},
        {"type": "session_ended", "transcript_url": "/api/transcripts/s1"},
    ]
    captured: list[_FakeWebSocket] = []

    @asynccontextmanager
    async def connect(url: str) -> AsyncIterator[_FakeWebSocket]:
        ws = _FakeWebSocket(frames)
        captured.append(ws)
        yield ws

    rec = await eval_emergence.collect_one_session(
        url="ws://fake",
        topic="话题",
        template="host_guest",
        ws_connect_fn=connect,
        budget=5.0,
    )
    assert rec.error is None
    assert rec.messages == [
        {"speaker": "host", "content": "你好"},
        {"speaker": "guest", "content": "我想补充"},
    ]
    assert rec.interruptions == [
        {"by": "guest", "target": "host", "at_segment": 1, "reason": "r"}
    ]
    # start_session was sent as the first WS frame.
    assert len(captured) == 1
    first = json.loads(captured[0].sent[0])
    assert first["type"] == "start_session"
    assert first["topic"] == "话题"
    assert first["template"] == "host_guest"


async def test_collect_one_session_server_error_marks_record() -> None:
    frames = [
        {"type": "error", "code": "ws_protocol_error", "message": "bad template"},
    ]
    connect = _fake_connect_factory([frames])
    rec = await eval_emergence.collect_one_session(
        url="ws://fake",
        topic="话题",
        template="bogus",
        ws_connect_fn=connect,
        budget=5.0,
    )
    assert rec.error is not None
    assert "server_error" in rec.error
    assert rec.messages == []
    assert rec.interruptions == []


async def test_collect_one_session_budget_expiry_terminates_by_budget() -> None:
    """No ``session_ended`` and no more frames → budget timer fires and we
    mark the record with ``terminated_by='budget'`` (NOT as an error, since
    the partial transcript is still valid for emergence measurement)."""
    frames = [
        {"type": "session_started", "session_id": "s1"},
        {"type": "sentence", "speaker": "host", "text": "部分内容"},
        # No session_ended; queue exhausted.
    ]
    connect = _fake_connect_factory([frames])
    rec = await eval_emergence.collect_one_session(
        url="ws://fake",
        topic="话题",
        template="host_guest",
        ws_connect_fn=connect,
        budget=0.1,  # very tight
    )
    # Budget termination is NOT a hard error — record stays usable.
    assert rec.error is None
    assert rec.terminated_by == "budget"
    assert len(rec.messages) == 1


async def test_run_n_sessions_runs_each_session_once() -> None:
    """Three scripted sessions → three records in order."""
    frame_sets = [
        [
            {"type": "session_started", "session_id": f"s{i}"},
            {"type": "sentence", "speaker": "host", "text": f"内容 {i}"},
            {"type": "session_ended"},
        ]
        for i in range(3)
    ]
    connect = _fake_connect_factory(frame_sets)
    records = await eval_emergence.run_n_sessions(
        url="ws://fake",
        topic="话题",
        template="host_guest",
        n=3,
        budget=5.0,
        ws_connect_fn=connect,
    )
    assert len(records) == 3
    assert [r.messages[0]["content"] for r in records] == [
        "内容 0",
        "内容 1",
        "内容 2",
    ]
    assert all(r.error is None for r in records)


async def test_end_to_end_report_from_mocked_sessions() -> None:
    """Wire run_n_sessions + compute_emergence_report end-to-end."""
    distinct_contents = [
        ("今天讨论远程办公对创造力的影响。", "我认为远程办公显著提升了创造力。"),
        ("人工智能会取代程序员吗？这是当下最热的话题。", "短期内不会，长期看会重塑行业。"),
        ("教育改革的核心在于评价体系的重塑。", "我从一线教学看到三个关键问题。"),
    ]
    frame_sets = [
        [
            {"type": "session_started"},
            {"type": "sentence", "speaker": "host", "text": host_text},
            {"type": "sentence", "speaker": "guest", "text": guest_text},
            {"type": "interruption", "by": "guest", "target": "host", "at_segment": i},
            {"type": "session_ended"},
        ]
        for i, (host_text, guest_text) in enumerate(distinct_contents)
    ]
    connect = _fake_connect_factory(frame_sets)
    records = await eval_emergence.run_n_sessions(
        url="ws://fake",
        topic="话题",
        template="debate",
        n=3,
        budget=5.0,
        ws_connect_fn=connect,
    )
    report = compute_emergence_report(
        topic="话题", template="debate", n_requested=3, sessions=records
    )
    assert report["n_completed"] == 3
    assert report["n_failed"] == 0
    assert report["interruption_counts"] == [1, 1, 1]
    assert report["interruption_count_mean"] == pytest.approx(1.0)
    assert report["interruption_count_variance"] == pytest.approx(0.0)
    assert report["interruption_timing_segments"] == {"0": 1, "1": 1, "2": 1}
    # Three distinct transcripts → AC1 met.
    assert report["ac1_met"] is True
    assert report["avg_diff"] > 0.30
