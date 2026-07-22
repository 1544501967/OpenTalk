"""Tests for ``scripts.eval_quality`` (plan §2.1 AC3 / P2.3).

The LLM is never called — ``_evaluate`` accepts a ``stream_fn`` injection
hook so we feed it deterministic async generators and exercise parsing +
average computation paths.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import AsyncIterator

import pytest

from scripts import eval_quality


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _write_transcript(tmp_path: Path) -> Path:
    data = {
        "topic": "远程办公是否降低创造力",
        "agents": [
            {"id": "host", "role": "主持人"},
            {"id": "guest", "role": "嘉宾"},
        ],
        "messages": [
            {"speaker": "host", "content": "你好，今天我们聊聊远程办公。"},
            {"speaker": "guest", "content": "我认为远程办公提升了创造力。"},
        ],
    }
    p = tmp_path / "t.json"
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return p


async def _mock_stream_ok(model, messages, temperature) -> AsyncIterator[str]:
    yield (
        '{"coherence": 4, "informativeness": 5, "reference": 3, '
        '"non_repetition": 4, "topic_advance": 5, "comment": "连贯引用略少"}'
    )


async def _mock_stream_fenced(model, messages, temperature) -> AsyncIterator[str]:
    yield '```json\n{"coherence": 3, "informativeness": 3, '
    yield '"reference": 3, "non_repetition": 3, "topic_advance": 3, '
    yield '"comment": "中规中矩"}\n```'


async def _mock_stream_not_json(model, messages, temperature) -> AsyncIterator[str]:
    yield "抱歉，我无法处理这个请求。"


# ---------------------------------------------------------------------------
# parse_eval_json
# ---------------------------------------------------------------------------


def test_parse_eval_json_direct() -> None:
    raw = (
        '{"coherence": 4, "informativeness": 5, "reference": 3, '
        '"non_repetition": 4, "topic_advance": 4, "comment": "ok"}'
    )
    parsed = eval_quality.parse_eval_json(raw)
    assert parsed is not None
    assert parsed["coherence"] == 4
    assert parsed["comment"] == "ok"


def test_parse_eval_json_markdown_fenced() -> None:
    raw = '```json\n{"coherence": 4, "informativeness": 5}\n```'
    assert eval_quality.parse_eval_json(raw) == {"coherence": 4, "informativeness": 5}


def test_parse_eval_json_embedded_in_prose() -> None:
    raw = '好的，我来打分：{"coherence": 4, "informativeness": 5} 希望有帮助。'
    parsed = eval_quality.parse_eval_json(raw)
    assert parsed == {"coherence": 4, "informativeness": 5}


def test_parse_eval_json_invalid_returns_none() -> None:
    assert eval_quality.parse_eval_json("") is None
    assert eval_quality.parse_eval_json("   ") is None
    assert eval_quality.parse_eval_json("totally not json") is None


# ---------------------------------------------------------------------------
# normalize_scores / compute_average
# ---------------------------------------------------------------------------


def test_normalize_scores_full_payload() -> None:
    data = {
        "coherence": 4,
        "informativeness": 5,
        "reference": 3,
        "non_repetition": 4,
        "topic_advance": 4,
        "comment": "不错",
    }
    r = eval_quality.normalize_scores(data)
    assert r["coherence"] == 4
    assert r["informativeness"] == 5
    assert r["comment"] == "不错"


def test_normalize_scores_rejects_out_of_range_and_garbage() -> None:
    data = {
        "coherence": 99,           # out of range
        "informativeness": 0,      # out of range
        "reference": "abc",        # not numeric
        "non_repetition": True,    # bool rejected
        "topic_advance": "4 分",   # numeric string recoverable
    }
    r = eval_quality.normalize_scores(data)
    assert r["coherence"] is None
    assert r["informativeness"] is None
    assert r["reference"] is None
    assert r["non_repetition"] is None
    assert r["topic_advance"] == 4


def test_compute_average_full() -> None:
    scores = {
        "coherence": 4,
        "informativeness": 5,
        "reference": 3,
        "non_repetition": 4,
        "topic_advance": 4,
    }
    # (4 + 5 + 3 + 4 + 4) / 5 = 4.0
    assert eval_quality.compute_average(scores) == pytest.approx(4.0)


def test_compute_average_partial() -> None:
    scores = {
        "coherence": 4,
        "informativeness": 5,
        "reference": None,
        "non_repetition": None,
        "topic_advance": None,
    }
    # only count present: (4 + 5) / 2 = 4.5
    assert eval_quality.compute_average(scores) == pytest.approx(4.5)


def test_compute_average_empty_returns_none() -> None:
    scores = {k: None for k, _ in eval_quality.DIMENSIONS}
    assert eval_quality.compute_average(scores) is None


# ---------------------------------------------------------------------------
# _load_transcript
# ---------------------------------------------------------------------------


def test_load_transcript_renders_role_tagged_lines(tmp_path: Path) -> None:
    p = _write_transcript(tmp_path)
    topic, text = eval_quality._load_transcript(p)
    assert topic == "远程办公是否降低创造力"
    assert "【主持人】你好" in text
    assert "【嘉宾】我认为" in text


# ---------------------------------------------------------------------------
# _evaluate — integration with mock LLM
# ---------------------------------------------------------------------------


async def test_evaluate_with_mock_llm_ok(tmp_path: Path) -> None:
    transcript = _write_transcript(tmp_path)
    result = await eval_quality._evaluate(
        transcript,
        model="test-model",
        temperature=0.2,
        timeout=5.0,
        stream_fn=_mock_stream_ok,
    )
    assert "error" not in result
    assert result["scores"]["coherence"] == 4
    assert result["scores"]["topic_advance"] == 5
    # (4 + 5 + 3 + 4 + 5) / 5 = 4.2
    assert result["average"] == pytest.approx(4.2)
    assert result["comment"] == "连贯引用略少"
    assert result["topic"] == "远程办公是否降低创造力"


async def test_evaluate_with_fenced_json(tmp_path: Path) -> None:
    """Fenced ```json ... ``` output is parsed by the fallback regex."""
    transcript = _write_transcript(tmp_path)
    result = await eval_quality._evaluate(
        transcript,
        model="m",
        temperature=0.2,
        timeout=5.0,
        stream_fn=_mock_stream_fenced,
    )
    assert "error" not in result
    assert result["average"] == pytest.approx(3.0)


async def test_evaluate_parse_error_is_structured(tmp_path: Path) -> None:
    transcript = _write_transcript(tmp_path)
    result = await eval_quality._evaluate(
        transcript,
        model="m",
        temperature=0.2,
        timeout=5.0,
        stream_fn=_mock_stream_not_json,
    )
    assert result["error"] == "parse_error"
    assert "raw" in result


async def test_evaluate_read_error_for_missing_file(tmp_path: Path) -> None:
    missing = tmp_path / "nope.json"
    result = await eval_quality._evaluate(
        missing,
        model="m",
        temperature=0.2,
        timeout=5.0,
        stream_fn=_mock_stream_ok,
    )
    assert "error" in result
    assert result["error"].startswith("read_error")
