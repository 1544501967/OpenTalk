"""Tests for :mod:`app.interruption.rule_candidates` (plan §5 P1.5).

Coverage mandated by the P1.5 acceptance criteria:

* Each of the five rules — ``question_mark`` / ``rhetorical_question`` /
  ``topic_transition`` / ``long_monologue`` / ``keyword_trigger`` — has
  at least one hit and one miss test.
* **Critical regression guard**: a plain declarative sentence ending in
  ``。`` does **not** become a candidate just because of the period
  (plan §5 P1.5 "ends_with_period 默认 off" correction). This was the
  key design fix that prevents the LLM from being called once per
  segment.
* ``long_monologue`` boundary cases (count = threshold-1 vs threshold).
* ``rules_enabled`` toggling: turning a rule off suppresses its match.
* Default config integration: passing an :class:`InterruptConfig` with
  the production ``candidate_rules`` dict yields the documented behavior.
"""

from __future__ import annotations

import pytest

from app.config import InterruptConfig
from app.interruption.rule_candidates import (
    DEFAULT_KEYWORD_TRIGGERS,
    DEFAULT_LONG_MONOLOGUE_THRESHOLD,
    is_candidate,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _all_on() -> dict[str, bool]:
    """Every documented rule enabled — for "any rule can match" tests."""
    return {
        "question_mark": True,
        "rhetorical_question": True,
        "topic_transition": True,
        "long_monologue": True,
        "keyword_trigger": True,
    }


def _all_off() -> dict[str, bool]:
    return {k: False for k in _all_on()}


# ---------------------------------------------------------------------------
# question_mark
# ---------------------------------------------------------------------------


class TestQuestionMark:
    def test_chinese_full_width_question_mark(self) -> None:
        assert is_candidate("你怎么看？", 1, _all_on()) == (True, "question_mark")

    def test_ascii_question_mark(self) -> None:
        assert is_candidate("what do you think?", 1, _all_on()) == (True, "question_mark")

    def test_question_mark_not_at_end_does_not_match(self) -> None:
        # The rule is *trailing* question mark — mid-sentence ? should not fire.
        assert is_candidate("?真的吗，让我想想。", 1, _all_on())[0] is False

    def test_disabled_does_not_match(self) -> None:
        rules = _all_off()
        rules["question_mark"] = False
        assert is_candidate("你怎么看？", 1, rules) == (False, None)


# ---------------------------------------------------------------------------
# rhetorical_question
# ---------------------------------------------------------------------------


class TestRhetoricalQuestion:
    def test_rhetorical_with_nandao(self) -> None:
        # question_mark wins when both rules are on (priority order).
        assert is_candidate("难道这样不对吗？", 1, _all_on()) == (True, "question_mark")

    def test_rhetorical_isolated(self) -> None:
        # Disable question_mark so rhetorical_question can surface.
        rules = _all_off()
        rules["rhetorical_question"] = True
        assert is_candidate("难道这样不对吗？", 1, rules) == (True, "rhetorical_question")

    def test_rhetorical_with_buye(self) -> None:
        rules = _all_off()
        rules["rhetorical_question"] = True
        assert is_candidate("这不也是一种解决思路吗？", 1, rules) == (True, "rhetorical_question")

    def test_rhetorical_with_bushi_ma(self) -> None:
        rules = _all_off()
        rules["rhetorical_question"] = True
        # "不是...吗" pattern: cue + "吗"
        assert is_candidate("这不是很好吗？", 1, rules) == (True, "rhetorical_question")

    def test_rhetorical_qi_cue(self) -> None:
        rules = _all_off()
        rules["rhetorical_question"] = True
        assert is_candidate("岂有此理？", 1, rules) == (True, "rhetorical_question")

    def test_plain_question_is_not_rhetorical(self) -> None:
        rules = _all_off()
        rules["rhetorical_question"] = True
        # Question mark but no rhetorical cue → not rhetorical.
        assert is_candidate("几点了？", 1, rules) == (False, None)

    def test_no_question_mark_no_rhetorical(self) -> None:
        rules = _all_off()
        rules["rhetorical_question"] = True
        # Cue but no question mark → not rhetorical.
        assert is_candidate("难道这事很简单", 1, rules) == (False, None)


# ---------------------------------------------------------------------------
# topic_transition
# ---------------------------------------------------------------------------


class TestTopicTransition:
    @pytest.mark.parametrize(
        "text,cue",
        [
            ("话说回来，我们之前聊到过这个。", "话说"),
            ("顺便提一下，明天的会议改期了。", "顺便"),
            ("另一方面，我们也需要考虑成本。", "另一方面"),
            ("对了，我刚才想起一件事。", "对了"),
            ("说到这个，我有类似的经历。", "说到"),
        ],
    )
    def test_transition_cue_matches(self, text: str, cue: str) -> None:
        # All rules on → topic_transition wins only if no earlier rule fired.
        # These samples end with non-? punctuation so question_mark and
        # rhetorical_question don't fire. long_monologue requires count >= 3.
        matched, rule = is_candidate(text, 1, _all_on())
        assert matched is True
        assert rule == "topic_transition"

    def test_no_transition_cue_no_match(self) -> None:
        rules = _all_off()
        rules["topic_transition"] = True
        assert is_candidate("今天天气不错。", 1, rules) == (False, None)


# ---------------------------------------------------------------------------
# long_monologue
# ---------------------------------------------------------------------------


class TestLongMonologue:
    def test_below_threshold_does_not_match(self) -> None:
        # count = threshold - 1 → no match.
        rules = _all_off()
        rules["long_monologue"] = True
        count = DEFAULT_LONG_MONOLOGUE_THRESHOLD - 1
        assert is_candidate("继续说。", count, rules) == (False, None)

    def test_at_threshold_matches(self) -> None:
        rules = _all_off()
        rules["long_monologue"] = True
        count = DEFAULT_LONG_MONOLOGUE_THRESHOLD
        assert is_candidate("继续说。", count, rules) == (True, "long_monologue")

    def test_above_threshold_matches(self) -> None:
        rules = _all_off()
        rules["long_monologue"] = True
        count = DEFAULT_LONG_MONOLOGUE_THRESHOLD + 5
        assert is_candidate("继续说。", count, rules) == (True, "long_monologue")

    def test_threshold_from_config_attribute(self) -> None:
        """A config carrying ``long_monologue_threshold`` overrides the default."""
        rules = _all_off()
        rules["long_monologue"] = True

        class _Cfg:
            long_monologue_threshold = 5

        # count=3 is below the override (5) → no match
        assert is_candidate("继续说。", 3, rules, config=_Cfg()) == (False, None)
        # count=5 hits the override → match
        assert is_candidate("继续说。", 5, rules, config=_Cfg()) == (True, "long_monologue")

    def test_priority_after_question(self) -> None:
        """A question on sentence 5 hits question_mark first (priority)."""
        # If both question_mark and long_monologue are on, question_mark wins.
        matched, rule = is_candidate("真的吗？", 5, _all_on())
        assert (matched, rule) == (True, "question_mark")


# ---------------------------------------------------------------------------
# keyword_trigger
# ---------------------------------------------------------------------------


class TestKeywordTrigger:
    def test_default_no_keywords_never_matches(self) -> None:
        assert DEFAULT_KEYWORD_TRIGGERS == ()
        rules = _all_off()
        rules["keyword_trigger"] = True
        # Even with the rule on, the empty default keyword list means no match.
        assert is_candidate("anything goes here。", 1, rules) == (False, None)

    def test_config_keywords_match(self) -> None:
        rules = _all_off()
        rules["keyword_trigger"] = True

        class _Cfg:
            keyword_triggers = ["STOP", "换话题"]

        assert is_candidate("我想 STOP 一下。", 1, rules, config=_Cfg()) == (
            True,
            "keyword_trigger",
        )

    def test_config_keywords_no_match(self) -> None:
        rules = _all_off()
        rules["keyword_trigger"] = True

        class _Cfg:
            keyword_triggers = ["不存在的词"]

        assert is_candidate("普通句子。", 1, rules, config=_Cfg()) == (False, None)


# ---------------------------------------------------------------------------
# CRITICAL: period sentence must not be a candidate by default
# ---------------------------------------------------------------------------


class TestNoPeriodRule:
    """The plan §5 P1.5 correction: ``ends_with_period`` is **not** a rule.

    A bare declarative sentence ending in ``。`` must not trigger any
    candidate. Otherwise every well-formed sentence becomes a candidate
    and the LLM judge is invoked once per segment — degenerate behavior
    that defeats the hybrid design.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "今天天气不错。",
            "我认为远程办公能提升效率。",
            "这是一个普通陈述句。",
            "Plain English declarative sentence.",
        ],
    )
    def test_period_sentence_not_candidate_by_default(self, text: str) -> None:
        # Default config + low count → no rule fires.
        config = InterruptConfig()
        result = is_candidate(text, 1, config.candidate_rules, config=config)
        assert result == (False, None), (
            f"period-ended sentence {text!r} became candidate via {result[1]!r}"
        )

    def test_period_sentence_with_high_count_matches_via_long_monologue(
        self,
    ) -> None:
        """A period sentence CAN be a candidate — but only via long_monologue."""
        config = InterruptConfig()
        count = DEFAULT_LONG_MONOLOGUE_THRESHOLD
        matched, rule = is_candidate(
            "继续说。", count, config.candidate_rules, config=config
        )
        assert matched is True
        # The matched rule must be long_monologue — proving the period itself
        # didn't trigger the candidate, the sentence count did.
        assert rule == "long_monologue"


# ---------------------------------------------------------------------------
# rules_enabled toggling + sparse override
# ---------------------------------------------------------------------------


class TestRulesEnabledToggle:
    def test_empty_dict_never_matches(self) -> None:
        # Empty dict → treat all rules as off → no match.
        assert is_candidate("你怎么看？", 5, {}) == (False, None)

    def test_none_dict_never_matches(self) -> None:
        # ``if not rules_enabled`` covers both empty and None.
        assert is_candidate("你怎么看？", 5, None) == (False, None)  # type: ignore[arg-type]

    def test_sparse_override_only_named_rules_considered(self) -> None:
        # Sparse dict: only question_mark is enabled.
        rules = {"question_mark": True}
        assert is_candidate("你怎么看？", 1, rules) == (True, "question_mark")
        # topic_transition cue present but rule not enabled → no match for that text.
        assert is_candidate("话说回来了。", 1, rules) == (False, None)

    def test_unknown_rule_keys_ignored(self) -> None:
        rules = {"unknown_rule": True, "question_mark": True}
        # Unknown key has no effect; question_mark still fires on ?
        assert is_candidate("怎么了？", 1, rules) == (True, "question_mark")


# ---------------------------------------------------------------------------
# Empty / edge inputs
# ---------------------------------------------------------------------------


class TestEdgeInputs:
    def test_empty_text_no_match(self) -> None:
        assert is_candidate("", 1, _all_on()) == (False, None)

    def test_whitespace_text_no_match(self) -> None:
        assert is_candidate("   ", 1, _all_on()) == (False, None)

    def test_zero_count_treated_as_no_match_for_long_monologue(self) -> None:
        rules = _all_off()
        rules["long_monologue"] = True
        # count=0 (sentinel for "no sentences yet") clamps to 0 → no match.
        assert is_candidate("继续。", 0, rules) == (False, None)

    def test_negative_count_clamped(self) -> None:
        rules = _all_off()
        rules["long_monologue"] = True
        # Defensive: negative count clamps to 0.
        assert is_candidate("继续。", -1, rules) == (False, None)
