"""Unit tests for app.transcript.editor.rebuild_transcript (pure function).

These cover the field-completion rules the PUT /api/sessions/{id}/transcript
endpoint relies on: id/event_seq monotonicity, config_version snapshot,
speaker→role fallback, content join, timestamp reuse+extension, interruption
preservation, empty-text tolerance, and the empty-payload guard. Top-level
metadata (template/config/agents/metrics/session_id/topic) must be untouched.
"""

from __future__ import annotations

import copy

import pytest

from app.transcript.editor import (
    EditorMessage,
    EditorPayload,
    EditorSegment,
    rebuild_transcript,
)


def _original() -> dict:
    """A realistic transcript dict with config/agents/messages/interruptions."""
    return {
        "session_id": "s1",
        "topic": "什么是AI",
        "template": "host_guest",
        "config": {"version": 7, "interrupt_frequency": 0.5},
        "agents": [
            {"id": "host", "role": "主持人", "persona": "...", "stance": "...", "interrupt_tendency": 0.2},
            {"id": "guest", "role": "嘉宾", "persona": "...", "stance": "...", "interrupt_tendency": 0.3},
        ],
        "messages": [
            {
                "id": "m1",
                "speaker": "host",
                "role": "主持人",
                "content": "原句一。原句二。",
                "segments": [
                    {"order": 0, "text": "原句一。", "event_seq": 0, "config_version": 7},
                    {"order": 1, "text": "原句二。", "event_seq": 1, "config_version": 7},
                ],
                "timestamp": 1.0,
            },
            {
                "id": "m2",
                "speaker": "guest",
                "role": "嘉宾",
                "content": "回应。",
                "segments": [
                    {"order": 0, "text": "回应。", "event_seq": 2, "config_version": 7},
                ],
                "timestamp": 5.0,
            },
        ],
        "interruptions": [
            {"id": "i1", "by": "guest", "target": "host", "at_message": "m1", "at_segment": 0, "reason": "抢话"}
        ],
        "metrics": {"total_interruptions": 1, "avg_segments_per_turn": 1.5, "duration_seconds": 9.0},
    }


def _payload(*pairs) -> EditorPayload:
    """Build a payload from (speaker, [text,...]) tuples; one segment per text."""
    messages = []
    for speaker, texts in pairs:
        messages.append(
            EditorMessage(speaker=speaker, segments=[EditorSegment(text=t) for t in texts])
        )
    return EditorPayload(messages=messages)


def test_basic_rebuild_fills_ids_and_global_event_seq():
    out = rebuild_transcript(_original(), _payload(("host", ["你好"]), ("guest", ["好的"])))
    msgs = out["messages"]
    assert [m["id"] for m in msgs] == ["m1", "m2"]
    # event_seq is globally monotonic across all messages/segments
    seqs = [s["event_seq"] for m in msgs for s in m["segments"]]
    assert seqs == [0, 1]
    # order resets to 0 within each message
    assert [s["order"] for s in msgs[0]["segments"]] == [0]
    assert [s["order"] for s in msgs[1]["segments"]] == [0]


def test_config_version_snapshotted_from_original_config():
    out = rebuild_transcript(_original(), _payload(("host", ["x"])))
    assert out["messages"][0]["segments"][0]["config_version"] == 7


def test_config_version_defaults_to_1_when_missing():
    original = _original()
    original["config"] = {}
    out = rebuild_transcript(original, _payload(("host", ["x"])))
    assert out["messages"][0]["segments"][0]["config_version"] == 1


def test_role_falls_back_to_speaker_when_unknown():
    # "teacher" is in neither messages nor agents → role == speaker id
    out = rebuild_transcript(_original(), _payload(("teacher", ["上课"])))
    assert out["messages"][0]["speaker"] == "teacher"
    assert out["messages"][0]["role"] == "teacher"


def test_role_taken_from_agents_when_not_in_messages():
    original = _original()
    original["agents"].append(
        {"id": "student", "role": "学生", "persona": "...", "stance": "...", "interrupt_tendency": 0.1}
    )
    out = rebuild_transcript(original, _payload(("student", ["懂了"])))
    assert out["messages"][0]["role"] == "学生"


def test_message_level_role_wins_over_agents():
    original = _original()
    # agent says role=旧, but an existing message says role=新 → message wins
    original["agents"][0] = {
        "id": "host", "role": "旧标签", "persona": "...", "stance": "...", "interrupt_tendency": 0.2,
    }
    # original messages[0].role is "主持人" → should win
    out = rebuild_transcript(original, _payload(("host", ["x"])))
    assert out["messages"][0]["role"] == "主持人"


def test_content_joins_segment_texts_with_space():
    out = rebuild_transcript(_original(), _payload(("host", ["句一。", "句二。"])))
    assert out["messages"][0]["content"] == "句一。 句二。"


def test_content_omits_empty_segments_but_keeps_them_in_segments():
    out = rebuild_transcript(_original(), _payload(("host", ["句一。", "", "句二。"])))
    segs = out["messages"][0]["segments"]
    assert [s["text"] for s in segs] == ["句一。", "", "句二。"]
    # empty text contributes nothing to content
    assert out["messages"][0]["content"] == "句一。 句二。"


def test_timestamp_reuses_original_slots_in_order():
    out = rebuild_transcript(_original(), _payload(("host", ["a"]), ("guest", ["b"])))
    assert out["messages"][0]["timestamp"] == 1.0
    assert out["messages"][1]["timestamp"] == 5.0


def test_timestamp_extends_past_original_end():
    # 3 edited messages but only 2 original timestamps → 3rd extends +1.0s
    out = rebuild_transcript(_original(), _payload(("host", ["a"]), ("guest", ["b"]), ("host", ["c"])))
    assert out["messages"][2]["timestamp"] == 6.0  # last_orig(5.0) + 1.0


def test_timestamp_starts_from_zero_when_original_empty():
    original = _original()
    original["messages"] = []
    out = rebuild_transcript(original, _payload(("host", ["a"]), ("guest", ["b"])))
    assert out["messages"][0]["timestamp"] == 0.0
    assert out["messages"][1]["timestamp"] == 1.0


def test_interruptions_preserved_verbatim():
    original = _original()
    intrs = original["interruptions"]
    out = rebuild_transcript(original, _payload(("host", ["x"])))
    assert out["interruptions"] == intrs
    assert out["interruptions"] is intrs  # preserved by reference (not re-mapped)


def test_empty_payload_raises_value_error():
    with pytest.raises(ValueError):
        rebuild_transcript(_original(), EditorPayload(messages=[]))


def test_toplevel_metadata_preserved():
    original = _original()
    out = rebuild_transcript(original, _payload(("host", ["x"])))
    assert out["session_id"] == "s1"
    assert out["topic"] == "什么是AI"
    assert out["template"] == "host_guest"
    assert out["config"] == original["config"]
    assert out["agents"] == original["agents"]
    assert out["metrics"] == original["metrics"]


def test_original_not_mutated():
    original = _original()
    snapshot = copy.deepcopy(original)
    rebuild_transcript(original, _payload(("host", ["x"]), ("guest", ["y"])))
    assert original == snapshot  # rebuild must not mutate its input


def test_segment_defaults_is_candidate_point_and_forced_split_false():
    out = rebuild_transcript(_original(), _payload(("host", ["x"])))
    seg = out["messages"][0]["segments"][0]
    assert seg["is_candidate_point"] is False
    assert seg["forced_split"] is False


def test_message_interruption_bookkeeping_reset():
    out = rebuild_transcript(_original(), _payload(("host", ["x"])))
    m = out["messages"][0]
    assert m["interrupted"] is False
    assert m["interrupted_after_segment"] is None
    assert m["dropped_segments"] == 0
