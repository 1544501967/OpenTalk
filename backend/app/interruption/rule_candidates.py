"""Rule-based candidate pre-filter (plan §5 P1.5).

The :func:`is_candidate` function is the cheap first stage of the hybrid
interruption judge (plan §5 P1.5 "规则预筛候选点"). For each segment the
Dispatcher hands to the Judge task, this module decides whether the
segment is *worth* spending an LLM call on. Non-candidates skip the LLM
entirely (verdict ``interrupt=False``), saving cost and latency.

Rule keys are stable identifiers that match the keys of
:data:`app.config._DEFAULT_CANDIDATE_RULES` / ``InterruptConfig.candidate_rules``:

* ``question_mark``       — segment ends with ``?`` / ``？`` (default on)
* ``rhetorical_question`` — question mark + rhetorical cue phrase
  ("难道" / "岂" / "不也" / "不是…吗") (default on)
* ``topic_transition``    — contains a topic-transition cue word
  ("话说" / "顺便" / "另一方面" / "对了" / "说到") (default on)
* ``long_monologue``      — speaker has produced >= N consecutive sentences,
  N defaults to :data:`DEFAULT_LONG_MONOLOGUE_THRESHOLD` (default on)
* ``keyword_trigger``     — matches any keyword in a configurable list
  (default off — there is no default keyword list)

Deliberate non-rule (plan §5 P1.5 correction): there is **no**
``ends_with_period`` rule. A bare sentence-final ``。`` / ``.`` does **not**
make a segment a candidate — otherwise every well-formed sentence would
qualify and the LLM would be invoked once per segment, defeating the
hybrid design.

The function is pure and side-effect-free so it can be unit-tested
table-driven and called from both the Dispatcher (to populate the
``is_candidate_point`` transcript flag — single source of truth) and the
Judge task (to decide whether to call the LLM).
"""

from __future__ import annotations

from typing import Optional

from app.config import InterruptConfig

# Default threshold for the long_monologue rule. A speaker who has produced
# this many consecutive sentences (inclusive of the current one) triggers
# the rule. Plan §5 P1.5 suggests default 3.
DEFAULT_LONG_MONOLOGUE_THRESHOLD: int = 3

# Topic-transition cue words. The list is deliberately short and
# high-precision — false positives here mean unnecessary LLM calls.
_TOPIC_TRANSITION_KEYWORDS: tuple[str, ...] = (
    "话说",
    "顺便",
    "另一方面",
    "对了",
    "说到",
)

# Rhetorical-cue substrings. A segment ending in a question mark is a
# rhetorical candidate if any of these appears.
_RHETORICAL_CUES: tuple[str, ...] = ("难道", "岂", "不也")

# Sentence-final question marks (Chinese + ASCII).
_QUESTION_MARK_CHARS: str = "？?"

# Default keyword-trigger list (empty = rule never matches even when on).
DEFAULT_KEYWORD_TRIGGERS: tuple[str, ...] = ()


# ---------------------------------------------------------------------------
# Internal primitives
# ---------------------------------------------------------------------------


def _ends_with_question_mark(text: str) -> bool:
    stripped = text.rstrip()
    return bool(stripped) and stripped[-1] in _QUESTION_MARK_CHARS


def _is_rhetorical_question(text: str) -> bool:
    """Question mark **and** a rhetorical cue phrase.

    The "不是…吗" pattern is matched as two co-occurring substrings
    ("不是" anywhere + "吗" anywhere) since the literal ellipsis is
    arbitrary text.
    """
    if not _ends_with_question_mark(text):
        return False
    if any(cue in text for cue in _RHETORICAL_CUES):
        return True
    if "不是" in text and "吗" in text:
        return True
    return False


def _has_topic_transition(text: str) -> bool:
    return any(kw in text for kw in _TOPIC_TRANSITION_KEYWORDS)


def _has_keyword(text: str, keywords) -> bool:
    return any(kw and kw in text for kw in keywords)


def _resolve_long_monologue_threshold(config: Optional[InterruptConfig]) -> int:
    """Pick the long-monologue threshold.

    Preference order:

    1. ``config.long_monologue_threshold`` if the config carries one
       (forward-compat — current :class:`InterruptConfig` does not).
    2. :data:`DEFAULT_LONG_MONOLOGUE_THRESHOLD`.

    The threshold is *not* derived from ``config.max_monologue_sentences``
    on purpose: that field is the hard turn-switch cap (plan §4.5), a
    different concept from "after N sentences the speaker becomes a
    candidate for LLM-based interruption".
    """
    if config is not None:
        override = getattr(config, "long_monologue_threshold", None)
        if isinstance(override, int) and override > 0:
            return override
    return DEFAULT_LONG_MONOLOGUE_THRESHOLD


def _resolve_keyword_triggers(config: Optional[InterruptConfig]) -> tuple[str, ...]:
    """Pick the keyword-trigger list from config (empty default)."""
    if config is not None:
        kw = getattr(config, "keyword_triggers", None)
        if isinstance(kw, (list, tuple)) and kw:
            return tuple(kw)
    return DEFAULT_KEYWORD_TRIGGERS


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def is_candidate(
    segment_text: str,
    speaker_consecutive_count: int,
    rules_enabled: dict,
    *,
    config: Optional[InterruptConfig] = None,
) -> tuple[bool, Optional[str]]:
    """Decide whether a segment is a candidate interruption point.

    Parameters
    ----------
    segment_text:
        The segment's text. Leading/trailing whitespace is tolerated; the
        question-mark rule strips it before checking the final char.
    speaker_consecutive_count:
        How many consecutive sentences the current speaker has produced,
        **including this one** (1-indexed). The Dispatcher passes
        ``sentence_count + 1`` since ``sentence_count`` is 0-indexed.
    rules_enabled:
        ``dict[str, bool]`` of rule switches. Missing keys are treated as
        ``False`` so callers can pass a sparse override. The canonical
        keys are listed at the top of this module; unknown keys are
        ignored.
    config:
        Optional :class:`InterruptConfig` for threshold / keyword-list
        overrides. ``None`` uses module defaults.

    Returns
    -------
    (matched, rule_key)
        ``rule_key`` is the canonical key of the first matching rule, or
        ``None`` when no rule matched. Evaluation order follows the key
        list in :data:`app.config._DEFAULT_CANDIDATE_RULES` so behavior
        is predictable across config edits:

        1. ``question_mark``
        2. ``rhetorical_question``
        3. ``topic_transition``
        4. ``long_monologue``
        5. ``keyword_trigger``

        A multi-matching segment (e.g. a rhetorical question also opens
        with "话说") reports the first-matching key; callers can disable
        a higher-priority rule to surface later ones in tests.
    """
    if not rules_enabled:
        return (False, None)

    text = segment_text or ""

    if rules_enabled.get("question_mark", False) and _ends_with_question_mark(text):
        return (True, "question_mark")

    if rules_enabled.get("rhetorical_question", False) and _is_rhetorical_question(text):
        return (True, "rhetorical_question")

    if rules_enabled.get("topic_transition", False) and _has_topic_transition(text):
        return (True, "topic_transition")

    if rules_enabled.get("long_monologue", False):
        threshold = _resolve_long_monologue_threshold(config)
        # Defensive: count may be negative if a caller mis-counts; clamp.
        count = speaker_consecutive_count if speaker_consecutive_count > 0 else 0
        if count >= threshold:
            return (True, "long_monologue")

    if rules_enabled.get("keyword_trigger", False):
        keywords = _resolve_keyword_triggers(config)
        if keywords and _has_keyword(text, keywords):
            return (True, "keyword_trigger")

    return (False, None)


__all__ = [
    "DEFAULT_LONG_MONOLOGUE_THRESHOLD",
    "DEFAULT_KEYWORD_TRIGGERS",
    "is_candidate",
]
