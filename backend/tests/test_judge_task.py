"""Tests for :mod:`app.interruption.judge_task` (plan §5 P1.5).

Coverage mandated by the P1.5 acceptance criteria (双队列集成):

* Pre-filter miss → fast-path verdict (``interrupt=False`` /
  ``reason="no_candidate"``) without invoking the LLM.
* Pre-filter hit + LLM says interrupt → interrupt verdict with the
  expected ``rule_matched`` and ``judge_raw_output`` fields.
* Pre-filter hit + LLM says no-interrupt → no-interrupt verdict.
* ``judge_latency_ms`` field populated (>= 0).
* Clean shutdown via the ``POISON_CANDIDATE_ID`` sentinel.
* Per-candidate exception → fallback verdict; task keeps running.
* End-to-end Dispatcher + real Judge integration: a question-mark
  candidate drives the LLM mock to fire an interruption that the
  Dispatcher observes through ``judge_out_q`` and acts on.
"""

from __future__ import annotations

import asyncio
from typing import AsyncIterator

import pytest

from app.config import InterruptConfig
from app.dispatcher.dispatcher import JudgeCandidate, JudgeVerdict
from app.interruption.judge_task import (
    POISON_CANDIDATE_ID,
    judge_loop,
)
from app.llm.client import LLMError


# ---------------------------------------------------------------------------
# Test doubles
# ---------------------------------------------------------------------------


class _FakeAgent:
    """Minimal Agent stub for the registry — only ``persona`` and
    ``interrupt_tendency`` are consumed by the judge task."""

    def __init__(self, agent_id: str, persona: str, tendency: float) -> None:
        self.id = agent_id
        self.role = "role"
        self.persona = persona
        self.stance = "stance"
        self.interrupt_tendency = tendency


def _make_candidate(
    *,
    candidate_id: str = "c1",
    speaker: str = "host",
    segment_text: str = "你认为呢？",
    segment_order: int = 0,
    other_speaker: str = "guest",
    speaker_recent_sentences: list[str] | None = None,
) -> JudgeCandidate:
    return JudgeCandidate(
        candidate_id=candidate_id,
        session_id="s1",
        speaker=speaker,
        segment_text=segment_text,
        segment_order=segment_order,
        message_id="m1",
        is_candidate_point=True,
        config_version=1,
        context={
            "other_speaker": other_speaker,
            "other_interrupt_tendency": 0.5,
            "speaker_interrupt_tendency": 0.5,
            "speaker_recent_sentences": speaker_recent_sentences
            or [segment_text],
            "rule_matched": "",
        },
    )


def _poison() -> JudgeCandidate:
    return JudgeCandidate(
        candidate_id=POISON_CANDIDATE_ID,
        session_id="",
        speaker="",
        segment_text="",
        segment_order=-1,
        message_id="",
        is_candidate_point=False,
        config_version=0,
    )


def _llm_yielding(json_str: str):
    """Mock LLM stream factory that yields a single JSON string."""

    async def _fn(model, messages, temperature) -> AsyncIterator[str]:
        yield json_str

    return _fn


def _llm_raising(exc: Exception):
    async def _fn(model, messages, temperature) -> AsyncIterator[str]:
        raise exc
        yield  # pragma: no cover

    return _fn


def _registry() -> dict[str, _FakeAgent]:
    return {
        "host": _FakeAgent("host", "主持人人设", 0.6),
        "guest": _FakeAgent("guest", "嘉宾人设", 0.4),
    }


def _config(**overrides) -> InterruptConfig:
    defaults = dict(min_turn_sentences=1, max_monologue_sentences=8, version=1)
    defaults.update(overrides)
    return InterruptConfig(**defaults)


# ---------------------------------------------------------------------------
# Fast-path: pre-filter miss
# ---------------------------------------------------------------------------


class TestPrefilterFastPath:
    async def test_non_candidate_skips_llm(self) -> None:
        """A non-candidate segment produces a fast verdict, LLM untouched."""
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # LLM would raise if called; fast path must avoid it.
        llm_fn = _llm_raising(AssertionError("LLM must not be called"))
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        # Short declarative sentence, count=1 → no rule matches.
        cand = _make_candidate(segment_text="今天天气不错。", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict: JudgeVerdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        assert verdict.candidate_id == "c1"
        assert verdict.interrupt is False
        assert verdict.reason == "no_candidate"
        assert verdict.rule_matched == ""
        # Latency populated.
        assert verdict.judge_latency_ms >= 0.0


# ---------------------------------------------------------------------------
# LLM-call path: pre-filter hit
# ---------------------------------------------------------------------------


class TestLlmJudgePath:
    async def test_candidate_with_llm_interrupt(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        llm_fn = _llm_yielding('{"interrupt": true, "reason": "想追问"}')
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        # Trailing question mark → question_mark rule fires.
        cand = _make_candidate(segment_text="你怎么看？", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        assert verdict.candidate_id == "c1"
        assert verdict.interrupt is True
        assert verdict.reason == "想追问"
        assert verdict.rule_matched == "question_mark"
        # judge_raw_output captured the raw LLM output.
        assert "interrupt" in verdict.judge_raw_output
        assert verdict.judge_latency_ms >= 0.0

    async def test_candidate_with_llm_no_interrupt(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        llm_fn = _llm_yielding('{"interrupt": false, "reason": "继续听"}')
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        cand = _make_candidate(segment_text="你怎么看？", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        assert verdict.interrupt is False
        assert verdict.reason == "继续听"
        assert verdict.rule_matched == "question_mark"

    async def test_long_monologue_path_uses_count(self) -> None:
        """Pre-filter hits long_monologue when count >= threshold."""
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        llm_fn = _llm_yielding('{"interrupt": true, "reason": "说太久了"}')
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        # Plain period sentence, but 3rd in a row → long_monologue fires.
        cand = _make_candidate(segment_text="继续说。", segment_order=2)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        assert verdict.interrupt is True
        assert verdict.rule_matched == "long_monologue"


# ---------------------------------------------------------------------------
# LLM failure paths
# ---------------------------------------------------------------------------


class TestLlmFailures:
    async def test_llm_returns_garbage_returns_parse_error_verdict(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        llm_fn = _llm_yielding("totally not json")
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        cand = _make_candidate(segment_text="你怎么看？", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        # Parse failure → conservative "don't interrupt".
        assert verdict.interrupt is False
        assert verdict.reason == "judge_parse_error"
        assert verdict.rule_matched == "question_mark"

    async def test_llm_raises_returns_llm_error_verdict(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        llm_fn = _llm_raising(LLMError("network failed"))
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        cand = _make_candidate(segment_text="你怎么看？", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        assert verdict.interrupt is False
        assert verdict.reason == "judge_llm_error"
        assert verdict.rule_matched == "question_mark"


# ---------------------------------------------------------------------------
# Missing other agent in registry
# ---------------------------------------------------------------------------


class TestMissingOtherAgent:
    async def test_missing_other_agent_fallback_verdict(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # LLM would raise if called.
        llm_fn = _llm_raising(AssertionError("LLM must not be called"))
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry={"host": _FakeAgent("host", "p", 0.5)},  # no guest
                topic="T",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        cand = _make_candidate(segment_text="你怎么看？", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        assert verdict.interrupt is False
        assert verdict.reason == "judge_missing_other_agent"
        # rule_matched is still recorded (pre-filter did match).
        assert verdict.rule_matched == "question_mark"


# ---------------------------------------------------------------------------
# Clean shutdown via poison sentinel
# ---------------------------------------------------------------------------


class TestCleanShutdown:
    async def test_poison_sentinel_exits_loop(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=_llm_yielding('{"interrupt": false, "reason": "x"}'),
            )
        )

        # Send poison immediately; loop must exit without emitting a verdict.
        judge_in_q.put_nowait(_poison())

        await asyncio.wait_for(task, timeout=1.0)
        assert task.done()
        # No verdict produced.
        assert judge_out_q.empty()

    async def test_poison_after_processing_still_exits(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=_llm_yielding('{"interrupt": false, "reason": "x"}'),
            )
        )

        cand = _make_candidate(segment_text="你怎么看？", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        v1 = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        assert v1.candidate_id == "c1"
        assert task.done()


# ---------------------------------------------------------------------------
# Per-candidate exception tolerance
# ---------------------------------------------------------------------------


class TestExceptionTolerance:
    async def test_one_bad_candidate_does_not_kill_task(self) -> None:
        """If processing one candidate raises unexpectedly, the task
        survives and processes the next one."""
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # A misconfigured rule list will make is_candidate raise (passing
        # None as rules_enabled is the easiest way).
        config = _config()
        # Sanity: real config has rules; we'll force a candidate-specific
        # exception by feeding a candidate with bad segment_order type.
        bad_cand = JudgeCandidate(
            candidate_id="bad",
            session_id="s1",
            speaker="host",
            segment_text="x？",
            # segment_order is typed int; pass a value that breaks ``+1``.
            segment_order=None,  # type: ignore[arg-type]
            message_id="m1",
            is_candidate_point=True,
            config_version=1,
            context={"other_speaker": "guest"},
        )
        good_cand = _make_candidate(
            candidate_id="good", segment_text="你怎么看？", segment_order=0
        )

        llm_fn = _llm_yielding('{"interrupt": true, "reason": "ok"}')
        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=config,
                llm_stream_fn=llm_fn,
            )
        )

        judge_in_q.put_nowait(bad_cand)
        judge_in_q.put_nowait(good_cand)
        judge_in_q.put_nowait(_poison())

        v1 = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        v2 = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        # First (bad) candidate produced a fallback verdict — task kept running.
        # The exception lands in the rule pre-filter's local handler, which
        # emits the more specific ``judge_prefilter_error`` reason (still
        # conservatively non-interrupting).
        assert v1.candidate_id == "bad"
        assert v1.interrupt is False
        assert v1.reason == "judge_prefilter_error"
        # Second (good) candidate processed normally.
        assert v2.candidate_id == "good"
        assert v2.interrupt is True


# ---------------------------------------------------------------------------
# Latency field
# ---------------------------------------------------------------------------


class TestLatencyField:
    async def test_latency_increases_with_llm_delay(self) -> None:
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        async def slow_llm(model, messages, temperature):
            await asyncio.sleep(0.05)  # 50ms LLM delay
            yield '{"interrupt": false, "reason": "x"}'

        task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=_registry(),
                topic="T",
                config=_config(),
                llm_stream_fn=slow_llm,
            )
        )

        cand = _make_candidate(segment_text="你怎么看？", segment_order=0)
        judge_in_q.put_nowait(cand)
        judge_in_q.put_nowait(_poison())

        verdict = await asyncio.wait_for(judge_out_q.get(), timeout=1.0)
        await asyncio.wait_for(task, timeout=1.0)

        # At least ~50ms of LLM delay should be visible in the latency
        # field. Use a generous lower bound to avoid CI flakiness.
        assert verdict.judge_latency_ms >= 25.0  # >= 25ms


# ---------------------------------------------------------------------------
# End-to-end Dispatcher + Judge integration
# ---------------------------------------------------------------------------


class TestDispatcherJudgeIntegration:
    """Wire the real judge_loop into a Dispatcher run and verify an
    LLM-driven interruption actually fires through ``judge_out_q`` →
    Dispatcher → ``interruption`` WS event.
    """

    async def test_real_judge_loop_drives_dispatcher_interruption(
        self, tmp_path, monkeypatch
    ) -> None:
        # Late import to avoid circulars at module load.
        from app.dispatcher.dispatcher import run_session
        from app.llm.sentence_stream import Segment

        # Stub Agent that yields 3 segments; the 2nd ends with a question
        # mark so question_mark fires and the LLM mock says "interrupt".
        class _StubAgent:
            def __init__(self, agent_id, role, segments, tendency=0.5):
                self.id = agent_id
                self.role = role
                self.persona = f"{role}-persona"
                self.stance = f"{role}-stance"
                self.interrupt_tendency = tendency
                self.segments = segments
                self.aclose_call_count = 0

            def stream_sentences(self, ctx):
                agent = self

                class _Iter:
                    def __init__(self_inner):
                        self_inner._idx = 0

                    def __aiter__(self_inner):
                        return self_inner

                    async def __anext__(self_inner):
                        if self_inner._idx >= len(agent.segments):
                            raise StopAsyncIteration
                        s = agent.segments[self_inner._idx]
                        self_inner._idx += 1
                        return s

                    async def aclose(self_inner):
                        agent.aclose_call_count += 1

                return _Iter()

        agent_a = _StubAgent(
            "host", "主持人",
            [
                Segment("第一句。"),
                Segment("第二句？"),  # ← candidate point (question_mark)
                Segment("第三句。"),
                Segment("第四句。"),
            ],
        )
        agent_b = _StubAgent("guest", "嘉宾", [Segment("回应。")])

        # LLM mock: always interrupt (so the first candidate triggers).
        async def llm_fn(model, messages, temperature):
            yield '{"interrupt": true, "reason": "想追问"}'

        from app.transcript.accumulator import TranscriptAccumulator

        acc = TranscriptAccumulator()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=50)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        registry = {agent_a.id: agent_a, agent_b.id: agent_b}
        judge_task = asyncio.create_task(
            judge_loop(
                judge_in_q,
                judge_out_q,
                agent_registry=registry,
                topic="测试",
                config=_config(),
                llm_stream_fn=llm_fn,
            )
        )

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="测试",
            template="host_guest",
            config=_config(),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=1.0,
            overload_timeout=1.0,
            # P2.1: inject a deterministic RNG so the interrupt_frequency
            # gate always passes (0.0 < 0.3) and the first candidate
            # becomes the first interruption, keeping the segment-order
            # assertion below stable.
            rng=lambda: 0.0,
        )

        # Shutdown the judge.
        judge_in_q.put_nowait(_poison())
        try:
            await asyncio.wait_for(judge_task, timeout=2.0)
        except asyncio.TimeoutError:
            judge_task.cancel()

        # Drain WS events and verify at least one interruption fired.
        events = []
        while not ws_out_q.empty():
            evt = ws_out_q.get_nowait()
            if evt is not None:
                events.append(evt)
        types = [e.type for e in events]
        assert "interruption" in types, (
            f"expected at least one interruption event; got {types}"
        )

        # The first interruption should target host at segment_order 1
        # (the question-mark sentence) — segment_order 0 ("第一句。") is
        # not a candidate so the LLM is never called for it.
        intr = next(e for e in events if e.type == "interruption")
        assert intr.by == "guest"
        assert intr.target == "host"
        assert intr.at_segment == 1
        assert intr.reason == "想追问"

        # The stub agent's iterator was closed (cancellation contract).
        assert agent_a.aclose_call_count >= 1

        # Transcript has the Interruption recorded with rule_matched /
        # judge_raw_output / judge_latency_ms debug fields.
        transcript = acc.get_transcript()
        assert len(transcript.interruptions) >= 1
        i0 = transcript.interruptions[0]
        assert i0.rule_matched == "question_mark"
        assert "interrupt" in i0.judge_raw_output
        assert i0.judge_latency_ms >= 0.0


# ---------------------------------------------------------------------------
# _run_judge_with_restart (in app.main) — crash-restart policy
# ---------------------------------------------------------------------------


class TestRunWithRestart:
    """The route-level wrapper restarts ``judge_loop`` once and gives up
    on the second crash (plan §5 P1.5). Tests monkeypatch
    ``app.main.judge_loop`` so we don't have to construct a real crash.
    """

    async def test_recovers_from_first_crash(self, monkeypatch) -> None:
        import app.main as main_mod
        from app.main import _run_judge_with_restart

        calls = {"n": 0}

        async def fake_judge_loop(judge_in_q, judge_out_q, **kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("first crash")
            # Second call: drain the poison sentinel and exit cleanly.
            cand = await judge_in_q.get()
            assert cand.candidate_id == POISON_CANDIDATE_ID

        monkeypatch.setattr(main_mod, "judge_loop", fake_judge_loop)

        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()
        stop_event = asyncio.Event()

        # Pre-load the poison so the second invocation can drain & exit.
        judge_in_q.put_nowait(_poison())

        await _run_judge_with_restart(
            judge_in_q,
            judge_out_q,
            agent_registry={},
            topic="T",
            config=_config(),
            stop_event=stop_event,
        )
        assert calls["n"] == 2, "judge_loop should have been called twice (crash + restart)"

    async def test_gives_up_after_two_crashes(self, monkeypatch) -> None:
        """Two consecutive crashes → wrapper exits without further retries."""
        import app.main as main_mod
        from app.main import _run_judge_with_restart

        calls = {"n": 0}

        async def always_crash(judge_in_q, judge_out_q, **kwargs):
            calls["n"] += 1
            raise RuntimeError(f"crash #{calls['n']}")

        monkeypatch.setattr(main_mod, "judge_loop", always_crash)

        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()
        stop_event = asyncio.Event()

        # Should return (not raise) after exhausting attempts.
        await _run_judge_with_restart(
            judge_in_q,
            judge_out_q,
            agent_registry={},
            topic="T",
            config=_config(),
            stop_event=stop_event,
        )
        assert calls["n"] == 2, (
            f"should have attempted exactly 2 times (initial + 1 restart); "
            f"got {calls['n']}"
        )

    async def test_clean_exit_no_restart(self, monkeypatch) -> None:
        """A clean return from ``judge_loop`` must NOT trigger a restart."""
        import app.main as main_mod
        from app.main import _run_judge_with_restart

        calls = {"n": 0}

        async def clean_judge_loop(judge_in_q, judge_out_q, **kwargs):
            calls["n"] += 1
            # Drain the poison and exit cleanly.
            await judge_in_q.get()

        monkeypatch.setattr(main_mod, "judge_loop", clean_judge_loop)

        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()
        stop_event = asyncio.Event()
        judge_in_q.put_nowait(_poison())

        await _run_judge_with_restart(
            judge_in_q,
            judge_out_q,
            agent_registry={},
            topic="T",
            config=_config(),
            stop_event=stop_event,
        )
        assert calls["n"] == 1, "clean exit should not trigger restart"

    async def test_cancelled_error_propagates(self, monkeypatch) -> None:
        """``asyncio.CancelledError`` must propagate (not be swallowed)."""
        import app.main as main_mod
        from app.main import _run_judge_with_restart

        async def cancelling_judge_loop(judge_in_q, judge_out_q, **kwargs):
            raise asyncio.CancelledError()

        monkeypatch.setattr(main_mod, "judge_loop", cancelling_judge_loop)

        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()
        stop_event = asyncio.Event()

        with pytest.raises(asyncio.CancelledError):
            await _run_judge_with_restart(
                judge_in_q,
                judge_out_q,
                agent_registry={},
                topic="T",
                config=_config(),
                stop_event=stop_event,
            )
