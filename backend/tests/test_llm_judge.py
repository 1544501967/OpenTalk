"""Tests for :mod:`app.interruption.llm_judge` (plan §5 P1.5).

Coverage mandated by the P1.5 acceptance criteria:

* Mock LLM returns valid JSON → parses correctly into ``(interrupt, reason)``.
* Mock LLM returns non-JSON / malformed JSON → ``judge_parse_error`` fallback.
* Mock LLM is slow → ``judge_timeout`` fallback.
* Mock LLM raises :class:`app.llm.client.LLMError` → ``judge_llm_error``.
* **Critical plan §4.5 invariant**: the prompt **contains** the other
  agent's ``interrupt_tendency`` value (assertion-locked).
* The prompt also contains the other agent's persona text and topic.
* ``parse_judge_json`` is exhaustively table-driven including tolerance
  for markdown-fenced JSON and prose-wrapped JSON.
"""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

import pytest

from app.config import InterruptConfig
from app.interruption.llm_judge import (
    DEFAULT_JUDGE_TIMEOUT,
    parse_judge_json,
    should_interrupt,
)
from app.llm.client import LLMError


# ---------------------------------------------------------------------------
# Mock LLM stream factories
# ---------------------------------------------------------------------------


def _stream_factory(chunks: list[str], *, delay: float = 0.0):
    """Build an async-gen factory yielding ``chunks`` token-by-token.

    ``delay`` between tokens lets us test the timeout path.
    """

    async def _fn(model, messages, temperature) -> AsyncIterator[str]:
        for c in chunks:
            if delay > 0:
                await asyncio.sleep(delay)
            yield c

    return _fn


def _raising_stream(exc: Exception):
    async def _fn(model, messages, temperature) -> AsyncIterator[str]:
        raise exc
        yield  # pragma: no cover - make this an async generator

    return _fn


# ---------------------------------------------------------------------------
# parse_judge_json — table-driven
# ---------------------------------------------------------------------------


class TestParseJudgeJson:
    @pytest.mark.parametrize(
        "raw,expected",
        [
            # Direct JSON, true/false, with/without reason.
            ('{"interrupt": true, "reason": "对方想追问"}', (True, "对方想追问")),
            ('{"interrupt": false, "reason": "继续听"}', (False, "继续听")),
            ('{"interrupt": true}', (True, "")),
            # Whitespace tolerated.
            ('  {"interrupt": true, "reason": "x"}  ', (True, "x")),
            # Markdown-fenced JSON.
            ('```json\n{"interrupt": true, "reason": "fenced"}\n```', (True, "fenced")),
            # Prose-wrapped JSON.
            (
                'The answer is {"interrupt": false, "reason": "nope"} thanks.',
                (False, "nope"),
            ),
            # Boolean as string tolerated? No — strict bool required.
        ],
    )
    def test_valid_inputs(self, raw: str, expected) -> None:
        assert parse_judge_json(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "not json at all",
            "{}",  # missing interrupt
            '{"interrupt": "yes"}',  # string not bool
            '{"interrupt": 1}',  # int not bool (1 is instance of int, not bool)
            '{"reason": "no interrupt field"}',
            "null",
            "[]",
        ],
    )
    def test_invalid_inputs_return_none(self, raw: str) -> None:
        assert parse_judge_json(raw) is None

    def test_int_one_is_not_bool(self) -> None:
        """Defensive: ``isinstance(True, int)`` is True in Python, but we
        require the literal JSON value to be a boolean."""
        # The JSON parser yields int for ``1``, bool for ``true``.
        assert parse_judge_json('{"interrupt": 1}') is None
        assert parse_judge_json('{"interrupt": true}') == (True, "")


# ---------------------------------------------------------------------------
# should_interrupt — happy paths
# ---------------------------------------------------------------------------


class TestShouldInterruptHappy:
    async def test_returns_parsed_verdict(self) -> None:
        config = InterruptConfig(judge_temperature=0.3)
        stream = _stream_factory(['{"interrupt": true, "reason": "想追问"}'])
        result = await should_interrupt(
            topic="远程办公",
            speaker_recent_sentences=["我认为效率提升了。"],
            other_agent_persona="你是一位主持人。",
            other_agent_interrupt_tendency=0.7,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
        )
        assert result == (True, "想追问")

    async def test_returns_false_verdict(self) -> None:
        config = InterruptConfig()
        stream = _stream_factory(['{"interrupt": false, "reason": "继续听"}'])
        result = await should_interrupt(
            topic="远程办公",
            speaker_recent_sentences=["我认为效率提升了。"],
            other_agent_persona="主持人",
            other_agent_interrupt_tendency=0.2,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
        )
        assert result == (False, "继续听")

    async def test_multi_chunk_json_assembled(self) -> None:
        """The LLM may stream the JSON across many chunks — we concatenate."""
        config = InterruptConfig()
        chunks = ['{', '"interrupt"', ': ', 'true', ', ', '"reason":', ' "x"', '}']
        stream = _stream_factory(chunks)
        result = await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
        )
        assert result == (True, "x")


# ---------------------------------------------------------------------------
# should_interrupt — failure fallbacks
# ---------------------------------------------------------------------------


class TestShouldInterruptFallbacks:
    async def test_timeout_returns_false(self) -> None:
        config = InterruptConfig()
        # Slow stream; tight timeout fires.
        stream = _stream_factory(["no", "json", "at", "all"], delay=0.5)
        result = await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
            timeout=0.05,
        )
        assert result == (False, "judge_timeout")

    async def test_parse_error_returns_false(self) -> None:
        config = InterruptConfig()
        # Non-JSON garbage with no embedded {...} block.
        stream = _stream_factory(["this is not json at all"])
        result = await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
        )
        assert result == (False, "judge_parse_error")

    async def test_invalid_json_field_returns_parse_error(self) -> None:
        config = InterruptConfig()
        # Valid JSON object but missing required ``interrupt`` field.
        stream = _stream_factory(['{"reason": "missing interrupt"}'])
        result = await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
        )
        assert result == (False, "judge_parse_error")

    async def test_llm_error_returns_llm_error(self) -> None:
        config = InterruptConfig()
        stream = _raising_stream(LLMError("simulated network failure"))
        result = await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
        )
        assert result == (False, "judge_llm_error")

    async def test_generic_exception_returns_judge_error(self) -> None:
        config = InterruptConfig()
        stream = _raising_stream(RuntimeError("unexpected boom"))
        result = await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=stream,
        )
        assert result == (False, "judge_error")

    async def test_default_timeout_is_5s(self) -> None:
        """Shipped default is 5.0s (raised from plan P1.5's 1.5s after real
        testing — glm-4-flash judge calls need ~2-4s; at 1.5s every judge
        timed out and all interruptions were suppressed)."""
        assert DEFAULT_JUDGE_TIMEOUT == 5.0


# ---------------------------------------------------------------------------
# should_interrupt — prompt injection (plan §4.5 critical invariant)
# ---------------------------------------------------------------------------


class TestPromptInjection:
    """The judge prompt MUST include the other agent's interrupt_tendency.

    Plan §4.5 makes this the canonical injection site for the
    ``interrupt_tendency`` value. The Judge uses it to bias the
    "should the other agent interrupt" decision. Asserting it appears in
    the prompt locks the contract.
    """

    async def test_prompt_contains_other_tendency_value(self) -> None:
        captured: list[dict] = []

        async def capturing_stream(model, messages, temperature):
            captured.extend(messages)
            yield '{"interrupt": false, "reason": "x"}'

        config = InterruptConfig()
        await should_interrupt(
            topic="远程办公",
            speaker_recent_sentences=["我认为效率提升了。"],
            other_agent_persona="你是一位主持人。",
            other_agent_interrupt_tendency=0.7,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=capturing_stream,
        )
        all_text = " ".join(m["content"] for m in captured)
        # 0.7 rendered as 0.70 (``{:.2f}``).
        assert "0.70" in all_text, (
            f"interrupt_tendency value not injected into prompt; got: {all_text!r}"
        )

    async def test_prompt_contains_other_persona(self) -> None:
        captured: list[dict] = []

        async def capturing_stream(model, messages, temperature):
            captured.extend(messages)
            yield '{"interrupt": false, "reason": "x"}'

        await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="SPECIAL_PERSONA_MARKER_XYZ",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=InterruptConfig(),
            llm_stream_fn=capturing_stream,
        )
        all_text = " ".join(m["content"] for m in captured)
        assert "SPECIAL_PERSONA_MARKER_XYZ" in all_text

    async def test_prompt_contains_topic_and_candidate_reason(self) -> None:
        captured: list[dict] = []

        async def capturing_stream(model, messages, temperature):
            captured.extend(messages)
            yield '{"interrupt": false, "reason": "x"}'

        await should_interrupt(
            topic="TOPIC_MARKER_XYZ",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=InterruptConfig(),
            llm_stream_fn=capturing_stream,
        )
        all_text = " ".join(m["content"] for m in captured)
        assert "TOPIC_MARKER_XYZ" in all_text
        assert "question_mark" in all_text

    async def test_temperature_forwarded_to_stream_fn(self) -> None:
        """The ``config.judge_temperature`` reaches the LLM call."""
        seen_temps: list[float] = []

        async def capturing_stream(model, messages, temperature):
            seen_temps.append(temperature)
            yield '{"interrupt": false, "reason": "x"}'

        config = InterruptConfig(judge_temperature=0.42)
        await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=config,
            llm_stream_fn=capturing_stream,
        )
        assert seen_temps == [0.42]


# ---------------------------------------------------------------------------
# speaker_recent_sentences windowing
# ---------------------------------------------------------------------------


class TestSpeakerRecentSentencesWindow:
    async def test_only_last_three_forwarded(self) -> None:
        """The judge sees at most the last 3 speaker sentences."""
        captured: list[dict] = []

        async def capturing_stream(model, messages, temperature):
            captured.extend(messages)
            yield '{"interrupt": false, "reason": "x"}'

        await should_interrupt(
            topic="T",
            speaker_recent_sentences=["s1.", "s2.", "s3.", "s4.", "s5."],
            other_agent_persona="P",
            other_agent_interrupt_tendency=0.5,
            candidate_reason="question_mark",
            config=InterruptConfig(),
            llm_stream_fn=capturing_stream,
        )
        all_text = " ".join(m["content"] for m in captured)
        # Only the last 3 should appear.
        assert "s4." in all_text and "s5." in all_text
        assert "s1." not in all_text
        assert "s2." not in all_text
