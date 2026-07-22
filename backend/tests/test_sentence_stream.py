"""Tests for ``app.llm.sentence_stream``.

Three layers of coverage:

1. ``test_case_matches_gold`` (parametrized over 30 gold-standard cases) — every
   case must produce the exact expected segment list (text *and* forced_split
   flag), covering Chinese / English / mixed / Markdown / quotes / lists /
   emoji / forced-split / whitespace / control chars / empty input.
2. ``test_boundary_f1`` — cumulative sentence-boundary F1 (±1 char tolerance)
   across all 30 cases; must be >= 0.95. The actual value is printed.
3. Dedicated ``test_forced_split_*`` and ``test_idle_split_*`` — focus on the
   two non-obvious emit triggers in isolation.

All tests use mock async iterators; no real LLM is invoked.
"""

from __future__ import annotations

from typing import AsyncIterator, List, Optional, Sequence

import pytest

from app.llm.sentence_stream import Segment, split_into_sentences


# ---------------------------------------------------------------------------
# 30 gold-standard cases
# ---------------------------------------------------------------------------
#
# Each case is a dict with:
#   id        — test id (also used as pytest param id)
#   text      — full input string
#   expected  — list of expected segment texts (concatenation is compared too)
#   forced    — optional list[bool] matching ``expected`` (default: all False)
#   chunks    — optional list[str] (default: char-by-char of ``text``)
#
# Cases are intentionally ordered by category to make review easier.

CASES: List[dict] = [
    # --- 纯中文 (1-4) ---
    {"id": "zh_one",         "text": "你好。",                              "expected": ["你好。"]},
    {"id": "zh_multi",       "text": "你好。我是小明。",                      "expected": ["你好。", "我是小明。"]},
    {"id": "zh_qe",          "text": "你好吗？我很好！",                      "expected": ["你好吗？", "我很好！"]},
    {"id": "zh_semi",        "text": "天亮了；起床吧。",                      "expected": ["天亮了；", "起床吧。"]},
    # --- 纯英文 (5-7) ---
    {"id": "en_one",         "text": "Hello world.",                        "expected": ["Hello world."]},
    {"id": "en_multi",       "text": "Hello. World.",                       "expected": ["Hello.", " World."]},
    {"id": "en_qe",          "text": "Are you sure? Yes!",                  "expected": ["Are you sure?", " Yes!"]},
    # --- 中英混排 (8-10) ---
    {"id": "mix1",           "text": "Hello 世界. Bye.",                    "expected": ["Hello 世界.", " Bye."]},
    {"id": "mix2",           "text": "你好 world. Goodbye 世界！",           "expected": ["你好 world.", " Goodbye 世界！"]},
    {"id": "mix3",           "text": "我说 hi。然后 bye。",                  "expected": ["我说 hi。", "然后 bye。"]},
    # --- Markdown (11-14) ---
    {"id": "md_bold",        "text": "This is **bold** text.",              "expected": ["This is **bold** text."]},
    {"id": "md_code",        "text": "Run `npm install` now.",              "expected": ["Run `npm install` now."]},
    {"id": "md_list",        "text": "- One.\n- Two.\n",                    "expected": ["- One.", "- Two."]},
    {"id": "md_olist",       "text": "1) First.\n2) Second.\n",             "expected": ["1) First.", "2) Second."]},
    # --- 引号嵌套 (15-16) ---
    {"id": "quote_zh",       "text": "她说：「你好。」然后走了。",            "expected": ["她说：「你好。", "」然后走了。"]},
    {"id": "quote_en",       "text": '"Hello." He left.',                   "expected": ['"Hello.', '" He left.']},
    # --- 列表 (17) ---
    {"id": "list_mid",       "text": "Steps:\n- A.\n- B.\n",                "expected": ["Steps:\n", "- A.", "- B."]},
    # --- Emoji (18-19) ---
    {"id": "emoji_suffix",   "text": "我爱 Python 🐍！",                     "expected": ["我爱 Python 🐍！"]},
    {"id": "emoji_mid",      "text": "你好 🌍. Bye.",                       "expected": ["你好 🌍.", " Bye."]},
    # --- forced_split: hard cut (20) ---
    {"id": "long_hard_cut",  "text": "a" * 100,
     "expected": ["a" * 80, "a" * 20], "forced": [True, False]},
    # --- forced_split: cut at Chinese comma (21) ---
    {"id": "long_zh_comma",  "text": "苹果好吃，" * 16 + "结束",
     "expected": ["苹果好吃，" * 16, "结束"], "forced": [True, False]},
    # --- forced_split: cut at English comma+space (22) ---
    {"id": "long_en_comma",  "text": "ab, cd, " * 12,
     "expected": ["ab, cd, " * 10, "ab, cd, " * 2], "forced": [True, False]},
    # --- forced_split: pure comma flow, Chinese (23) ---
    {"id": "flow_comma_zh",  "text": "苹果，橘子，" * 20 + "结束",
     "expected": [("苹果，橘子，" * 20 + "结束")[:81],
                  ("苹果，橘子，" * 20 + "结束")[81:]],
     "forced": [True, False]},
    # --- forced_split: long mixed with spaces (24) ---
    {"id": "long_mixed",     "text": "abc def ghi " * 10,
     "expected": [("abc def ghi " * 10)[:80], ("abc def ghi " * 10)[80:]],
     "forced": [True, False]},
    # --- 空白 / 控制字符 (25-26) ---
    {"id": "whitespace",     "text": "  hello.  world.  ",                  "expected": ["  hello.", "  world."]},
    {"id": "control_chars",  "text": "hello\tworld.\n",                     "expected": ["hello\tworld."]},
    # --- 连续终止符 / 残留 \n (27-29) ---
    {"id": "consecutive_terms", "text": "hi.\n.\n.\nbye.",
     "expected": ["hi.", ".", ".", "bye."]},
    {"id": "trailing_nl",    "text": "hello.\n",                            "expected": ["hello."]},
    {"id": "multi_term",     "text": "yes.\n.no.\n",                        "expected": ["yes.", ".", "no."]},
    # --- 空输入 (30) ---
    {"id": "empty",          "text": "",                                    "expected": []},
]


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _char_chunks(text: str) -> List[str]:
    """Default chunking: one character per token."""
    return list(text)


async def _astream(chunks: Sequence[str]) -> AsyncIterator[str]:
    """Wrap a list of strings into an async iterator (the LLM-token shape)."""
    for c in chunks:
        yield c


def _boundaries(segment_texts: List[str]) -> List[int]:
    """Character positions in concatenated text after each segment except last."""
    out: List[int] = []
    pos = 0
    for s in segment_texts[:-1]:
        pos += len(s)
        out.append(pos)
    return out


def _match_boundaries(
    pred: List[int], gold: List[int], tolerance: int = 1
) -> tuple[int, int, int]:
    """Greedy one-to-one match within ``tolerance``. Returns (tp, fp, fn)."""
    matched = [False] * len(gold)
    tp = 0
    for p in pred:
        for i, g in enumerate(gold):
            if not matched[i] and abs(p - g) <= tolerance:
                matched[i] = True
                tp += 1
                break
    fp = len(pred) - tp
    fn = len(gold) - tp
    return tp, fp, fn


# Disable idle split for F1/gold tests so timing is deterministic.
_HUGE_IDLE_MS = 10**9


# ---------------------------------------------------------------------------
# Layer 1: per-case exact match
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("case", CASES, ids=[c["id"] for c in CASES])
async def test_case_matches_gold(case: dict) -> None:
    """Each case: predicted segment texts and forced_split flags == gold."""
    chunks: List[str] = case.get("chunks") or _char_chunks(case["text"])
    expected: List[str] = case["expected"]
    expected_forced: List[bool] = case.get("forced", [False] * len(expected))

    got: List[Segment] = []
    async for seg in split_into_sentences(_astream(chunks), idle_threshold_ms=_HUGE_IDLE_MS):
        got.append(seg)

    got_texts = [s.text for s in got]
    got_forced = [s.forced_split for s in got]

    assert got_texts == expected, (
        f"{case['id']}: text mismatch\n  got={got_texts!r}\n  exp={expected!r}"
    )
    assert got_forced == expected_forced, (
        f"{case['id']}: forced_split mismatch\n  got={got_forced!r}\n  exp={expected_forced!r}"
    )


# ---------------------------------------------------------------------------
# Layer 2: cumulative boundary F1
# ---------------------------------------------------------------------------

async def test_boundary_f1(capsys: pytest.CaptureFixture[str]) -> None:
    """Cumulative sentence-boundary F1 across all 30 cases must be >= 0.95."""
    total_tp = total_fp = total_fn = 0
    per_case: List[tuple[str, int, int, int, List[int], List[int]]] = []

    for case in CASES:
        chunks: List[str] = case.get("chunks") or _char_chunks(case["text"])
        expected: List[str] = case["expected"]

        got: List[Segment] = []
        async for seg in split_into_sentences(_astream(chunks), idle_threshold_ms=_HUGE_IDLE_MS):
            got.append(seg)

        got_texts = [s.text for s in got]
        # Sanity: text content must be preserved (else boundary comparison is
        # meaningless).
        assert "".join(got_texts) == "".join(expected), (
            f"{case['id']}: concat mismatch\n  got={got_texts!r}\n  exp={expected!r}"
        )

        pred_b = _boundaries(got_texts)
        gold_b = _boundaries(expected)
        tp, fp, fn = _match_boundaries(pred_b, gold_b, tolerance=1)
        total_tp += tp
        total_fp += fp
        total_fn += fn
        per_case.append((case["id"], tp, fp, fn, pred_b, gold_b))

    precision = total_tp / (total_tp + total_fp) if (total_tp + total_fp) else 1.0
    recall = total_tp / (total_tp + total_fn) if (total_tp + total_fn) else 1.0
    f1 = (
        2 * precision * recall / (precision + recall)
        if (precision + recall)
        else 1.0
    )

    lines = [
        "",
        "===== Boundary F1 Report =====",
        f"Total: TP={total_tp} FP={total_fp} FN={total_fn}",
        f"Precision={precision:.4f} Recall={recall:.4f} F1={f1:.4f}",
    ]
    for cid, tp, fp, fn, pb, gb in per_case:
        lines.append(f"  {cid:<20} TP={tp} FP={fp} FN={fn} pred={pb} gold={gb}")
    report = "\n".join(lines)
    print(report, flush=True)
    # Also write to stderr so it surfaces under pytest's default capture
    # (``-s`` is still the cleanest way to see it on success).
    import sys
    print(report, file=sys.stderr, flush=True)

    # Require F1 >= 0.95 per the plan §5 P1.2 acceptance criteria.
    assert f1 >= 0.95, f"boundary F1 {f1:.4f} below 0.95"


# ---------------------------------------------------------------------------
# Layer 3a: dedicated forced_split test (pure comma flow)
# ---------------------------------------------------------------------------

async def test_forced_split_pure_comma_flow() -> None:
    """A long Chinese sentence with only commas must trigger forced_split.

    Plan §5 P1.2: "纯逗号流水句应触发 forced_split=True".
    """
    text = "今天天气真好，" * 30  # 7 chars per group * 30 = 210 chars, no terminator
    chunks = _char_chunks(text)

    got: List[Segment] = []
    async for seg in split_into_sentences(_astream(chunks), idle_threshold_ms=_HUGE_IDLE_MS):
        got.append(seg)

    # 1. At least one forced_split segment.
    forced_count = sum(1 for s in got if s.forced_split)
    assert forced_count >= 1, f"expected >=1 forced_split, got {forced_count}"

    # 2. Every forced_split segment must respect the max_len cap (<= 80 chars).
    for s in got:
        if s.forced_split:
            assert len(s.text) <= 80, (
                f"forced_split segment exceeds max_len: {len(s.text)} chars"
            )

    # 3. Text content is fully preserved across segments.
    assert "".join(s.text for s in got) == text, "text content lost across segments"

    # 4. No terminator appeared in the input, so the only emit triggers possible
    #    are forced_split and end-of-stream flush; the final segment should not
    #    be marked forced_split (it's the residual flush).
    assert got[-1].forced_split is False, "last segment must be the residual flush"


async def test_forced_split_no_splitter_hard_cuts() -> None:
    """No splitter in the buffer → hard-cut at exactly ``max_len`` chars."""
    text = "x" * 200  # no splitter, no terminator
    got: List[Segment] = []
    async for seg in split_into_sentences(_astream(list(text)), idle_threshold_ms=_HUGE_IDLE_MS):
        got.append(seg)

    # Each forced segment must be exactly max_len (80) chars because there is
    # no splitter to cut at.
    forced = [s for s in got if s.forced_split]
    assert len(forced) >= 1
    for s in forced:
        assert len(s.text) == 80, f"expected hard-cut at 80, got {len(s.text)}"

    # Text content preserved.
    assert "".join(s.text for s in got) == text


# ---------------------------------------------------------------------------
# Layer 3b: dedicated idle-split tests
# ---------------------------------------------------------------------------

class _FakeClock:
    """Time function that advances by pre-set intervals (ms) on each call.

    ``intervals_ms[i]`` is the gap added before returning the i-th timestamp.
    Out-of-bounds calls reuse the last interval (or 0 if empty) so tests don't
    have to preallocate a slot for every consumer of ``time_fn``.
    """

    def __init__(self, intervals_ms: Sequence[float]) -> None:
        self._intervals = list(intervals_ms)
        self._t = 0.0
        self._i = 0

    def __call__(self) -> float:
        if self._i < len(self._intervals):
            self._t += self._intervals[self._i] / 1000.0
            self._i += 1
        # Subsequent calls (beyond pre-set) keep returning the last value so
        # the idle check sees a stable, no-gap stream.
        return self._t


async def test_idle_split_triggers_above_threshold() -> None:
    """Gap > 300ms with non-empty buffer must flush the buffer as a segment."""
    # Two tokens; the second arrives 500ms after the first.
    clock = _FakeClock(intervals_ms=[0, 500])

    async def tokens() -> AsyncIterator[str]:
        yield "hello"
        yield " world"

    got: List[Segment] = []
    # min_idle_emit=0 disables the short-buffer hold so this exercises pure
    # idle-threshold behavior (default 6 would hold 5-char "hello" — see
    # test_idle_min_emit_holds_short_buffer).
    async for seg in split_into_sentences(
        tokens(), time_fn=clock, idle_threshold_ms=300.0, min_idle_emit=0
    ):
        got.append(seg)

    # Expected: idle flush emits "hello" when the second token arrives; the
    # residual " world" flushes at end-of-stream.
    assert [s.text for s in got] == ["hello", " world"]
    # Idle flush must not set forced_split (it is not a max-length fallback).
    assert all(s.forced_split is False for s in got)


async def test_idle_split_inactive_below_threshold() -> None:
    """Gap <= 300ms must NOT trigger an idle flush."""
    clock = _FakeClock(intervals_ms=[0, 100])  # 100ms gap, below 300ms

    async def tokens() -> AsyncIterator[str]:
        yield "hello"
        yield " world"

    got: List[Segment] = []
    async for seg in split_into_sentences(tokens(), time_fn=clock, idle_threshold_ms=300.0):
        got.append(seg)

    # Single segment flushed at end-of-stream.
    assert [s.text for s in got] == ["hello world"]


async def test_idle_split_respects_custom_threshold() -> None:
    """A custom threshold (50ms here) flips the same gap into an idle flush."""
    clock = _FakeClock(intervals_ms=[0, 100])

    async def tokens() -> AsyncIterator[str]:
        yield "foo"
        yield "bar"

    got: List[Segment] = []
    async for seg in split_into_sentences(
        tokens(), time_fn=clock, idle_threshold_ms=50.0, min_idle_emit=0
    ):
        got.append(seg)

    assert [s.text for s in got] == ["foo", "bar"]


async def test_idle_min_emit_holds_short_buffer() -> None:
    """Default min_idle_emit=6: a short buffer (< 6 chars) is NOT flushed on
    idle — it merges with the next token. Fixes one speaker's turn fragmenting
    into many lines (e.g. '但其实呢' + '？' + long sentence → one segment)."""
    clock = _FakeClock(intervals_ms=[0, 500])  # 500ms gap > 300ms threshold

    async def tokens() -> AsyncIterator[str]:
        yield "但其实呢"  # 4 chars < 6 → held despite idle gap
        yield "？"  # merges with held buffer → "但其实呢？" (one segment)

    got: List[Segment] = []
    async for seg in split_into_sentences(tokens(), time_fn=clock, idle_threshold_ms=300.0):
        got.append(seg)

    # Without min_idle_emit, "但其实呢" would flush on idle (500ms gap),
    # then "？" would emit as its own lone-punctuation segment. With the
    # hold, they merge into one segment.
    assert [s.text for s in got] == ["但其实呢？"]


async def test_idle_min_emit_flushes_long_buffer() -> None:
    """When buffer reaches min_idle_emit (>= 6 chars), an idle gap DOES flush
    — the hold only protects short fragments."""
    clock = _FakeClock(intervals_ms=[0, 500])

    async def tokens() -> AsyncIterator[str]:
        yield "足够长的前缀"  # 6 chars >= 6 → flushed on idle
        yield " 后缀。"

    got: List[Segment] = []
    async for seg in split_into_sentences(tokens(), time_fn=clock, idle_threshold_ms=300.0):
        got.append(seg)

    assert [s.text for s in got] == ["足够长的前缀", " 后缀。"]
