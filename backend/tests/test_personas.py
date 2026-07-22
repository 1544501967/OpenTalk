"""Tests for the P3.1 persona-template registry and per-template factories.

Covers:

* Each of the four templates (host_guest / debate / teacher_student /
  casual_chat) returns the expected pair shape from ``build_agents`` and a
  sensible :class:`InterruptConfig` from ``default_config``.
* The registry in :mod:`app.agents.personas` dispatches correctly and
  raises ``ValueError`` on unknown ids (preserving the P1.3 contract).
* Plan §4.5 invariant: ``interrupt_tendency`` is never embedded in persona
  or stance text.
"""

from __future__ import annotations

import pytest

from app.agents.agent import Agent
from app.agents.personas import (
    build_agents,
    casual_chat,
    debate,
    default_config,
    host_guest,
    list_templates,
    supported_templates,
    teacher_student,
)
from app.config import InterruptConfig


# ---------------------------------------------------------------------------
# Registry: list / supported / dispatch
# ---------------------------------------------------------------------------


def test_registry_supports_four_templates() -> None:
    """P3.1 ships exactly four templates; order keeps host_guest first."""
    ids = supported_templates()
    assert ids == ["host_guest", "debate", "teacher_student", "casual_chat"]


def test_list_templates_returns_metadata_for_all_four() -> None:
    """``list_templates`` exposes id / name / description for the API."""
    items = list_templates()
    assert len(items) == 4
    assert all({"id", "name", "description"} <= set(item.keys()) for item in items)
    assert items[0]["id"] == "host_guest"
    ids = [item["id"] for item in items]
    assert ids == ["host_guest", "debate", "teacher_student", "casual_chat"]
    for item in items:
        assert isinstance(item["name"], str) and item["name"]
        assert isinstance(item["description"], str) and item["description"]


def test_registry_build_agents_unknown_template_raises() -> None:
    """Unknown template id → ValueError (preserves P1.3 contract)."""
    with pytest.raises(ValueError, match="unknown template"):
        build_agents(template="does_not_exist")


def test_registry_default_config_unknown_template_raises() -> None:
    with pytest.raises(ValueError, match="unknown template"):
        default_config("does_not_exist")


def test_registry_default_template_is_host_guest() -> None:
    """Default ``template=`` argument keeps host_guest for backward compat."""
    a, b = build_agents(topic="X")
    assert (a.id, b.id) == ("host", "guest")


# ---------------------------------------------------------------------------
# Per-template: build_agents shape + interrupt_tendency defaults
# ---------------------------------------------------------------------------


def _assert_two_agents(pair: tuple[Agent, Agent], id_a: str, id_b: str) -> None:
    a, b = pair
    assert isinstance(a, Agent) and isinstance(b, Agent)
    assert a.id == id_a
    assert b.id == id_b
    assert a.role and b.role
    assert a.persona and b.persona
    assert a.stance and b.stance
    # Plan §4.5 invariant: interrupt_tendency never embedded in prompt text.
    for agent in (a, b):
        assert "interrupt_tendency" not in agent.persona
        assert "interrupt_tendency" not in agent.stance


def test_host_guest_build_agents() -> None:
    host, guest = host_guest.build_agents(topic="远程办公")
    _assert_two_agents((host, guest), "host", "guest")
    assert host.interrupt_tendency == pytest.approx(0.6)
    assert guest.interrupt_tendency == pytest.approx(0.4)


def test_debate_build_agents() -> None:
    pro, con = debate.build_agents(topic="AI 取代程序员")
    _assert_two_agents((pro, con), "pro", "con")
    assert pro.role == "正方"
    assert con.role == "反方"
    assert pro.interrupt_tendency == pytest.approx(0.65)
    assert con.interrupt_tendency == pytest.approx(0.65)


def test_teacher_student_build_agents() -> None:
    teacher, student = teacher_student.build_agents(topic="相对论")
    _assert_two_agents((teacher, student), "teacher", "student")
    assert teacher.role == "老师"
    assert student.role == "学生"
    assert teacher.interrupt_tendency == pytest.approx(0.3)
    assert student.interrupt_tendency == pytest.approx(0.15)


def test_casual_chat_build_agents() -> None:
    a, b = casual_chat.build_agents(topic="周末去哪玩")
    _assert_two_agents((a, b), "a", "b")
    assert a.role == "朋友A"
    assert b.role == "朋友B"
    assert a.interrupt_tendency == pytest.approx(0.4)
    assert b.interrupt_tendency == pytest.approx(0.3)


def test_each_template_clamps_interrupt_tendency() -> None:
    """Defensive clamp to [0, 1] works in every template factory."""
    host, guest = host_guest.build_agents(
        host_interrupt_tendency=99.0, guest_interrupt_tendency=-99.0
    )
    assert host.interrupt_tendency == 1.0
    assert guest.interrupt_tendency == 0.0

    pro, con = debate.build_agents(
        pro_interrupt_tendency=99.0, con_interrupt_tendency=-99.0
    )
    assert pro.interrupt_tendency == 1.0
    assert con.interrupt_tendency == 0.0

    teacher, student = teacher_student.build_agents(
        teacher_interrupt_tendency=99.0, student_interrupt_tendency=-99.0
    )
    assert teacher.interrupt_tendency == 1.0
    assert student.interrupt_tendency == 0.0

    a, b = casual_chat.build_agents(
        a_interrupt_tendency=99.0, b_interrupt_tendency=-99.0
    )
    assert a.interrupt_tendency == 1.0
    assert b.interrupt_tendency == 0.0


# ---------------------------------------------------------------------------
# Per-template: default_config sanity
# ---------------------------------------------------------------------------


def test_host_guest_default_config_matches_global_defaults() -> None:
    """host_guest.default_config() mirrors InterruptConfig() field defaults.

    Backward-compat guard: prior to P3.1 the WS layer constructed
    ``InterruptConfig(**client_config)`` with no template base, so the
    effective base was the schema default. host_guest.default_config must
    reproduce that so existing clients see no behavior shift.
    """
    cfg = host_guest.default_config()
    base = InterruptConfig()
    assert cfg.interrupt_frequency == base.interrupt_frequency
    assert cfg.candidate_rules == base.candidate_rules
    assert cfg.judge_temperature == base.judge_temperature
    assert cfg.max_consecutive_interruptions == base.max_consecutive_interruptions
    assert cfg.min_turn_sentences == base.min_turn_sentences
    assert cfg.max_monologue_sentences == base.max_monologue_sentences
    assert cfg.cooldown_sentences == base.cooldown_sentences


def test_debate_default_config_is_high_interruption() -> None:
    cfg = debate.default_config()
    assert isinstance(cfg, InterruptConfig)
    assert cfg.interrupt_frequency == pytest.approx(0.6)
    assert cfg.interrupt_frequency > 0.5
    assert cfg.max_consecutive_interruptions >= 3
    # All candidate rules enabled (including keyword_trigger).
    assert all(cfg.candidate_rules.values())


def test_teacher_student_default_config_is_low_interruption() -> None:
    cfg = teacher_student.default_config()
    assert isinstance(cfg, InterruptConfig)
    assert cfg.interrupt_frequency == pytest.approx(0.15)
    assert cfg.interrupt_frequency < 0.2
    assert cfg.min_turn_sentences >= 2
    assert cfg.max_monologue_sentences >= 10  # room for teacher explanations


def test_casual_chat_default_config_is_medium_interruption() -> None:
    cfg = casual_chat.default_config()
    assert isinstance(cfg, InterruptConfig)
    assert cfg.interrupt_frequency == pytest.approx(0.3)
    assert 0.2 < cfg.interrupt_frequency < 0.5


def test_registry_default_config_dispatch_matches_module() -> None:
    """``default_config(id)`` returns the same fields as the module's own."""
    for tid, module in [
        ("host_guest", host_guest),
        ("debate", debate),
        ("teacher_student", teacher_student),
        ("casual_chat", casual_chat),
    ]:
        via_registry = default_config(tid)
        via_module = module.default_config()
        assert via_registry.interrupt_frequency == via_module.interrupt_frequency
        assert via_registry.candidate_rules == via_module.candidate_rules
        assert via_registry.min_turn_sentences == via_module.min_turn_sentences


# ---------------------------------------------------------------------------
# Template metadata sanity (used by GET /api/templates)
# ---------------------------------------------------------------------------


def test_each_template_module_exposes_metadata() -> None:
    for module in (host_guest, debate, teacher_student, casual_chat):
        assert isinstance(module.TEMPLATE_ID, str) and module.TEMPLATE_ID
        assert isinstance(module.TEMPLATE_NAME, str) and module.TEMPLATE_NAME
        assert (
            isinstance(module.TEMPLATE_DESCRIPTION, str)
            and module.TEMPLATE_DESCRIPTION
        )


def test_template_descriptions_are_distinct_and_informative() -> None:
    items = list_templates()
    descriptions = [item["description"] for item in items]
    # No copy-paste regressions: each description is unique and non-trivial.
    assert len(set(descriptions)) == len(descriptions)
    for d in descriptions:
        assert len(d) >= 20
