"""Phase 2.1 tests — interrupt_frequency probability gate + config
hot-update (``update_config``) + config_version provenance.

These complement ``test_dispatcher.py`` / ``test_judge_task.py`` by
exercising the three P2.1 acceptance criteria in isolation:

1. **Probability gate** — with ``interrupt_frequency=0.0`` the gate
   never fires even when the judge always returns ``interrupt=True``;
   with ``1.0`` every candidate interruption fires.
2. **Hot update** — ``_apply_config_update`` merges fields and bumps
   ``version``; the next segment emitted carries the new version.
3. **Snapshot semantics** — ``judge_task._process_candidate`` deep-
   copies the config so a mid-evaluation ``update_config`` does not
   alter the verdict for the segment that triggered it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from app.config import InterruptConfig
from app.dispatcher.dispatcher import (
    JudgeCandidate,
    JudgeVerdict,
    run_session,
)
from app.interruption.judge_task import _process_candidate
from app.llm.sentence_stream import Segment
from app.main import _apply_config_update
from app.transcript.accumulator import TranscriptAccumulator
from app.transcript.schema import AgentRecord

# Re-use the proven fakes from test_dispatcher by importing them lazily
# (kept here to avoid cross-file coupling in the test layer).
from tests.test_dispatcher import FakeAgent, _config, _drain_q, _mock_judge_factory, _stop_judge  # noqa: E402


# ---------------------------------------------------------------------------
# Probability gate (interrupt_frequency)
# ---------------------------------------------------------------------------


class TestInterruptFrequencyGate:
    """AC: ``interrupt_frequency`` actually modulates interruption rate."""

    async def _run_with(
        self,
        *,
        interrupt_frequency: float,
        rng_returns: float,
        tmp_path: Path,
    ) -> list:
        """Drive a 2-turn session where the judge always says interrupt.

        Returns the emitted WSEvent list (drained from ``ws_out_q``).
        """
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("第一句。"), Segment("第二句？"), Segment("第三句。")],
        )
        agent_b = FakeAgent("guest", "嘉宾", [Segment("回应。")])
        acc = TranscriptAccumulator()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        # Judge returns interrupt=True ONLY for candidate points
        # (mirrors what the real judge_loop does after rule_candidates
        # pre-filtering). Without this guard the mock would say "interrupt"
        # on segment 0 too, defeating the "first candidate" assertion.
        def _rule(c: JudgeCandidate) -> JudgeVerdict:
            if c.is_candidate_point:
                return JudgeVerdict(
                    candidate_id=c.candidate_id,
                    interrupt=True,
                    reason="always",
                    rule_matched="question_mark",
                )
            return JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False, reason="no"
            )

        judge_task = await _mock_judge_factory(
            judge_in_q,
            judge_out_q,
            rule=_rule,
        )

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="测试频率",
            template="host_guest",
            config=_config(interrupt_frequency=interrupt_frequency),
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.5,
            overload_timeout=0.5,
            # Deterministic RNG: every call returns the same value so we
            # can assert "always" vs "never" without flakiness.
            rng=lambda: rng_returns,
        )
        await _stop_judge(judge_task, judge_in_q)
        return await _drain_q(ws_out_q)

    async def test_freq_zero_never_interrupts(self, tmp_path: Path) -> None:
        """interrupt_frequency=0.0 ⇒ ``rng() < 0.0`` never true."""
        events = await self._run_with(
            interrupt_frequency=0.0, rng_returns=0.0, tmp_path=tmp_path
        )
        types = [e.type for e in events]
        assert "interruption" not in types, types
        # Every turn_ended carries interrupted=False.
        for e in events:
            if e.type == "turn_ended":
                assert e.interrupted is False

    async def test_freq_one_always_interrupts(self, tmp_path: Path) -> None:
        """interrupt_frequency=1.0 ⇒ ``rng() < 1.0`` always true.

        First segment is non-candidate (no rule match) so judge is
        skipped; second segment ends with ？ (question_mark) so the
        candidate fires. With freq=1.0 the very first candidate must
        produce an interruption on segment_order=1.
        """
        events = await self._run_with(
            interrupt_frequency=1.0, rng_returns=0.999, tmp_path=tmp_path
        )
        types = [e.type for e in events]
        assert types.count("interruption") >= 1
        intr = next(e for e in events if e.type == "interruption")
        assert intr.at_segment == 1  # first candidate point
        assert intr.reason == "always"

    async def test_freq_gate_blocks_when_rng_above_threshold(
        self, tmp_path: Path
    ) -> None:
        """freq=0.3, rng returns 0.5 ⇒ gate fails ⇒ no interruption.

        This is the discriminating case: judge said True, but the gate
        suppresses the interruption. Verifies the gate is actually
        applied between verdict and apply_interruption.
        """
        events = await self._run_with(
            interrupt_frequency=0.3, rng_returns=0.5, tmp_path=tmp_path
        )
        types = [e.type for e in events]
        assert "interruption" not in types, (
            "rng=0.5 should fail the 0.3 gate; no interruptions expected"
        )


# ---------------------------------------------------------------------------
# Hot update (_apply_config_update)
# ---------------------------------------------------------------------------


class TestApplyConfigUpdate:
    """AC: ``update_config`` merges fields + bumps version monotonically."""

    def test_merges_known_fields(self) -> None:
        cfg = InterruptConfig()
        before = cfg.version
        new_version = _apply_config_update(
            cfg,
            {
                "interrupt_frequency": 0.9,
                "judge_temperature": 0.7,
                "max_consecutive_interruptions": 5,
            },
        )
        assert new_version == before + 1
        assert cfg.version == before + 1
        assert cfg.interrupt_frequency == 0.9
        assert cfg.judge_temperature == 0.7
        assert cfg.max_consecutive_interruptions == 5

    def test_replaces_candidate_rules_wholesale(self) -> None:
        """Plan P2.1: candidate_rules replaces (not deep-merges)."""
        cfg = InterruptConfig()
        original_rules = dict(cfg.candidate_rules)
        # Send a partial rules dict — the field is replaced verbatim.
        _apply_config_update(
            cfg,
            {"candidate_rules": {"question_mark": False}},
        )
        assert cfg.candidate_rules == {"question_mark": False}
        # Original entries are gone (replace semantics, not merge).
        assert "long_monologue" not in cfg.candidate_rules
        assert original_rules != cfg.candidate_rules

    def test_unknown_keys_ignored(self) -> None:
        cfg = InterruptConfig()
        before = cfg.version
        _apply_config_update(cfg, {"does_not_exist": 123, "topic": "x"})
        # Version still bumped (an update was attempted).
        assert cfg.version == before + 1
        # No new attribute appeared on the model.
        assert not hasattr(cfg, "does_not_exist")
        assert not hasattr(cfg, "topic")

    def test_invalid_value_skipped_other_fields_still_applied(self) -> None:
        """A bad value for one field doesn't abort the whole update."""
        cfg = InterruptConfig()
        before = cfg.version
        # interrupt_frequency has ge=0.0 le=1.0; 5.0 must be rejected.
        _apply_config_update(
            cfg,
            {"interrupt_frequency": 5.0, "judge_temperature": 1.5},
        )
        # judge_temperature was valid ⇒ applied.
        assert cfg.judge_temperature == 1.5
        # interrupt_frequency stayed at the default.
        assert cfg.interrupt_frequency == InterruptConfig().interrupt_frequency
        # Version bumped exactly once for the whole update.
        assert cfg.version == before + 1

    def test_version_from_payload_is_ignored(self) -> None:
        """Server owns the version field; client cannot force it."""
        cfg = InterruptConfig()
        before = cfg.version
        _apply_config_update(cfg, {"version": 999, "interrupt_frequency": 0.5})
        # Bumped by exactly 1 from the server-side counter.
        assert cfg.version == before + 1
        assert cfg.version != 999

    def test_non_dict_payload_is_noop_but_safe(self) -> None:
        cfg = InterruptConfig()
        before = cfg.version
        result = _apply_config_update(cfg, "not a dict")
        assert result == before
        assert cfg.version == before


# ---------------------------------------------------------------------------
# config_version provenance + judge snapshot semantics
# ---------------------------------------------------------------------------


class TestConfigVersionProvenance:
    """AC: every transcript MsgSegment records the config.version that
    was active when it was emitted; hot updates bump the version and
    subsequent segments carry the new value."""

    async def test_segment_carries_config_version(self, tmp_path: Path) -> None:
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("第一句。"), Segment("第二句。"), Segment("第三句。")],
        )
        agent_b = FakeAgent(
            "guest", "嘉宾",
            [Segment("回1。"), Segment("回2。"), Segment("回3。")],
        )
        acc = TranscriptAccumulator()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        cfg = _config(version=7)
        judge_task = await _mock_judge_factory(
            judge_in_q,
            judge_out_q,
            rule=lambda c: JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False, reason="no"
            ),
        )

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="版本溯源",
            template="host_guest",
            config=cfg,
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.5,
            overload_timeout=0.5,
            rng=lambda: 0.0,
        )
        await _stop_judge(judge_task, judge_in_q)

        transcript = acc.get_transcript()
        # Every segment records the version that was active at emit time.
        for msg in transcript.messages:
            for seg in msg.segments:
                assert seg.config_version == 7, (
                    f"segment {msg.id}/{seg.order} expected config_version=7, "
                    f"got {seg.config_version}"
                )

    async def test_hot_update_bumps_version_for_subsequent_segments(
        self, tmp_path: Path
    ) -> None:
        """A hot ``_apply_config_update`` call between segment emissions
        bumps the version; segments emitted afterwards carry the new value.

        Strategy: the judge rule callback is the natural "between segments"
        hook — by the time the dispatcher awaits the verdict for segment 0,
        that segment's ``config_version`` is already recorded. We mutate
        the shared config inside the rule; segment 1 onward sees the bump.
        """
        agent_a = FakeAgent(
            "host", "主持人",
            [Segment("A1。"), Segment("A2。"), Segment("A3。")],
        )
        agent_b = FakeAgent(
            "guest", "嘉宾",
            [Segment("B1。"), Segment("B2。"), Segment("B3。")],
        )
        acc = TranscriptAccumulator()
        ws_out_q: asyncio.Queue = asyncio.Queue(maxsize=100)
        judge_in_q: asyncio.Queue = asyncio.Queue()
        judge_out_q: asyncio.Queue = asyncio.Queue()

        cfg = _config(version=1)
        mutated = {"done": False}

        def _rule(c: JudgeCandidate) -> JudgeVerdict:
            # Mutate once, after the first segment of the whole session
            # has already been recorded with the original version.
            if not mutated["done"] and c.speaker == "host":
                mutated["done"] = True
                _apply_config_update(cfg, {"interrupt_frequency": 0.8})
            return JudgeVerdict(
                candidate_id=c.candidate_id, interrupt=False, reason="no"
            )

        judge_task = await _mock_judge_factory(
            judge_in_q,
            judge_out_q,
            rule=_rule,
        )

        await run_session(
            ws=None,
            ws_out_q=ws_out_q,
            accumulator=acc,
            agents=[agent_a, agent_b],
            topic="热更新",
            template="host_guest",
            config=cfg,
            judge_in_q=judge_in_q,
            judge_out_q=judge_out_q,
            out_dir=tmp_path,
            max_turns=2,
            judge_timeout=0.5,
            overload_timeout=0.5,
            rng=lambda: 0.0,
        )
        await _stop_judge(judge_task, judge_in_q)

        transcript = acc.get_transcript()
        assert len(transcript.messages) == 2
        host_msg, guest_msg = transcript.messages

        # Host's first segment was emitted before the hot update fired
        # (the mutation happens inside the rule, which runs after
        # append_and_emit). It carries the original version.
        assert host_msg.segments[0].config_version == 1, (
            f"host seg 0 expected version=1, got "
            f"{host_msg.segments[0].config_version}"
        )
        # Subsequent host segments + the entire guest turn were emitted
        # after the bump, so they carry version=2.
        for seg in host_msg.segments[1:]:
            assert seg.config_version == 2, (
                f"host seg {seg.order} expected version=2, got {seg.config_version}"
            )
        for seg in guest_msg.segments:
            assert seg.config_version == 2, (
                f"guest seg {seg.order} expected version=2, got {seg.config_version}"
            )


# ---------------------------------------------------------------------------
# Judge task snapshot semantics
# ---------------------------------------------------------------------------


class TestJudgeConfigSnapshot:
    """AC: judge_task snapshots config so a mid-evaluation update_config
    can't retroactively change the verdict for the current candidate."""

    async def test_process_candidate_uses_snapshot_not_live_config(
        self,
    ) -> None:
        """``_process_candidate`` should read from a deep copy: mutating
        the live config after the call starts must not change the
        rule-key decision already computed."""
        cfg = InterruptConfig()
        # Set candidate_rules so the rhetorical_question rule fires for
        # the test segment.
        cfg.candidate_rules = {
            "question_mark": True,
            "rhetorical_question": False,
            "topic_transition": False,
            "long_monologue": False,
            "keyword_trigger": False,
        }

        # Build a minimal candidate: question-mark segment.
        candidate = JudgeCandidate(
            candidate_id="c1",
            session_id="s1",
            speaker="host",
            segment_text="是吗？",
            segment_order=0,
            message_id="m1",
            is_candidate_point=True,
            config_version=cfg.version,
            context={
                "other_speaker": "guest",
                "speaker_recent_sentences": ["是吗？"],
                "rule_matched": "question_mark",
            },
        )

        # other_agent in the registry.
        class _Other:
            id = "guest"
            persona = "嘉宾-persona"
            interrupt_tendency = 0.5

        registry = {"guest": _Other()}

        # LLM stub: record the candidate_rules it sees via config arg.
        seen_rules: list[dict] = []

        async def llm_fn(model, messages, temperature):
            seen_rules.append(dict(cfg.candidate_rules))
            yield '{"interrupt": false, "reason": "no"}'

        # Start processing, then mid-call mutate the live config's
        # candidate_rules. The snapshot must shield _process_candidate
        # from seeing the new values.
        async def _mutate_after_start():
            await asyncio.sleep(0)  # yield once
            cfg.candidate_rules = {
                "question_mark": False,  # mutated mid-evaluation
                "rhetorical_question": False,
                "topic_transition": False,
                "long_monologue": False,
                "keyword_trigger": False,
            }

        # Drive both concurrently. _process_candidate is a coroutine so
        # we can interleave with the mutator.
        # The verdict's rule_matched should still be "question_mark"
        # (snapshot value), not "" (mutated value).
        verdict, _ = await asyncio.gather(
            _process_candidate(
                candidate=candidate,
                agent_registry=registry,
                topic="测试",
                config=cfg,
                llm_stream_fn=llm_fn,
            ),
            _mutate_after_start(),
        )

        assert verdict.rule_matched == "question_mark", (
            "judge task should snapshot config; rule_matched should reflect "
            "the pre-mutation state, not the mid-evaluation mutation"
        )


# ---------------------------------------------------------------------------
# Black-box: agent_records_from_agents smoke (keeps test file self-contained)
# ---------------------------------------------------------------------------


def _agent_record() -> AgentRecord:
    """Tiny helper kept local to avoid widening imports."""
    return AgentRecord(
        id="x", role="r", persona="p", stance="s", interrupt_tendency=0.5
    )


def test_agent_record_smoke() -> None:
    rec = _agent_record()
    assert rec.id == "x"
