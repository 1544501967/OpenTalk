"""LLM-based judge: decides whether the other agent should interrupt (P1.5).

The judge is the second stage of the hybrid interruption mechanism. It is
called only at candidate points (segments that passed the cheap
:mod:`app.interruption.rule_candidates` pre-filter). The Judge task
(:mod:`app.interruption.judge_task`) is the sole caller in production —
this module is kept side-effect-free and injectable so unit tests can
exercise the prompt-construction / JSON-parsing / timeout logic without a
live LLM.

Prompt design (plan §4.5 ``interrupt_tendency`` consumption path)
----------------------------------------------------------------
``other_agent_interrupt_tendency`` (float 0–1) is injected into the
prompt as a numeric bias. Plan §4.5 forbids injecting it anywhere else
(notably the Agent persona system prompt) — this is the **only** site.
The unit test ``test_prompt_contains_other_tendency`` assert-locks the
injection.

Failure modes (plan §5 P1.5 + §7 R2/R8)
---------------------------------------
* Timeout (default 1.5s) → ``(False, "judge_timeout")`` (conservative —
  don't interrupt if we can't decide in time).
* LLM call raises :class:`app.llm.client.LLMError` → ``(False,
  "judge_llm_error")``.
* LLM call raises any other exception → ``(False, "judge_error")``.
* Non-JSON or malformed JSON response → ``(False, "judge_parse_error")``.
  We tolerate ``{"interrupt": ...}`` fenced in markdown or surrounded by
  prose (best-effort regex extraction).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from typing import Any, AsyncIterator, Awaitable, Callable, Optional

from app.config import InterruptConfig
from app.llm.client import LLMError

logger = logging.getLogger("opentalk.judge")

# Plan §5 P1.5 + §7 R2 default judge timeout.
# Plan P1.5 set 1.5s; raised to 5.0 for real models — glm-4-flash judge
# calls need ~2-4s, so 1.5s made every judge time out (no interruptions).
# See app.dispatcher.dispatcher.DEFAULT_JUDGE_TIMEOUT.
DEFAULT_JUDGE_TIMEOUT: float = 5.0

# Plan §5 P1.1 default judge model (env-overridable).
DEFAULT_JUDGE_MODEL: str = "gpt-4o-mini"

# Type alias for the LLM stream function. Matches ``stream_chat``'s shape.
LLMStreamFn = Callable[..., AsyncIterator[str]]


def _judge_model() -> str:
    """Resolve the judge model id from env (``JUDGE_MODEL``)."""
    return os.environ.get("JUDGE_MODEL") or DEFAULT_JUDGE_MODEL


# ---------------------------------------------------------------------------
# Prompt construction
# ---------------------------------------------------------------------------


def _build_prompt(
    *,
    topic: str,
    speaker_recent_sentences: list[str],
    other_agent_persona: str,
    other_agent_interrupt_tendency: float,
    candidate_reason: str,
) -> list[dict[str, str]]:
    """Build the OpenAI chat messages list for the judge call.

    The prompt is JSON-mode shaped: system instruction asks for a strict
    ``{"interrupt": bool, "reason": str}`` response; the user turn
    carries topic, recent context, the candidate reason, and the
    **other** agent's persona + interrupt_tendency.

    The ``other_agent_interrupt_tendency`` is rendered with 2 decimals
    (e.g. ``0.70``) so the assertion in
    ``test_prompt_contains_other_tendency`` is stable across float
    formatting quirks.
    """
    recent_trim = speaker_recent_sentences[-3:] if speaker_recent_sentences else []
    recent_text = " ".join(s for s in recent_trim if s).strip() or "(暂无上下文)"

    system = (
        "你是一场双人访谈的中央打断裁判。"
        "你的任务是基于当前发言者最近几句话、对方的人设与打断倾向，"
        "判断【对方】现在是否应该立刻打断当前发言者。\n"
        "核心原则：真实访谈里打断是常态而非例外——为了让对话生动、有来有回，"
        "你应当适度积极地触发打断，不要默认让对方把话说完。\n"
        "判断标准：\n"
        "- 在候选点（问号收尾 / 话题转换词 / 已连续多句）出现时，默认倾向于 interrupt=true。\n"
        "- 对方打断倾向是 0 到 1 的数值：>= 0.5 时更应返回 interrupt=true，越高表示越急于插话。\n"
        "- 仅当发言正处在一个完整论证的关键中段、打断会严重割裂语义时，才 interrupt=false。\n"
        "请仅返回 JSON：{\"interrupt\": true|false, \"reason\": \"一句简短中文依据\"}。"
        "禁止输出 JSON 以外的内容。"
    )
    user = (
        f"【话题】{topic}\n"
        f"【当前发言者最近几句】{recent_text}\n"
        f"【候选原因】{candidate_reason}\n"
        f"【对方人设】{other_agent_persona}\n"
        f"【对方打断倾向】{other_agent_interrupt_tendency:.2f}\n"
        f"请输出 JSON 判断。"
    )
    return [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]


# ---------------------------------------------------------------------------
# JSON parsing with tolerance
# ---------------------------------------------------------------------------


# Matches the first ``{...}`` block (non-greedy, dot-all) for fallback
# extraction when the model wraps the JSON in markdown fences or prose.
_JSON_OBJECT_RE: re.Pattern[str] = re.compile(r"\{.*?\}", re.DOTALL)


def parse_judge_json(raw: str) -> Optional[tuple[bool, str]]:
    """Parse the LLM's raw output into ``(interrupt, reason)``.

    Returns ``None`` on any parse failure (caller's contract is to fall
    back to "don't interrupt"). Tolerates:

    * Direct JSON: ``{"interrupt": true, "reason": "..."}``.
    * JSON wrapped in ```json ... ``` fences.
    * JSON surrounded by prose (first ``{...}`` block wins).

    Exposed at module scope so tests can drive it table-driven without
    invoking the LLM.
    """
    if not raw or not raw.strip():
        return None

    def _try_load(s: str) -> Optional[tuple[bool, str]]:
        try:
            data = json.loads(s)
        except json.JSONDecodeError:
            return None
        if not isinstance(data, dict):
            return None
        interrupt = data.get("interrupt")
        # Strict bool check — ``isinstance(True, int)`` is True in Python,
        # so we explicitly require ``bool``.
        if not isinstance(interrupt, bool):
            return None
        reason = data.get("reason", "")
        if not isinstance(reason, str):
            reason = str(reason)
        return (interrupt, reason.strip())

    direct = _try_load(raw)
    if direct is not None:
        return direct

    match = _JSON_OBJECT_RE.search(raw)
    if match:
        return _try_load(match.group(0))
    return None


# ---------------------------------------------------------------------------
# Public entrypoint
# ---------------------------------------------------------------------------


async def should_interrupt(
    *,
    topic: str,
    speaker_recent_sentences: list[str],
    other_agent_persona: str,
    other_agent_interrupt_tendency: float,
    candidate_reason: str,
    config: InterruptConfig,
    llm_stream_fn: Optional[LLMStreamFn] = None,
    timeout: float = DEFAULT_JUDGE_TIMEOUT,
) -> tuple[bool, str]:
    """Ask the judge LLM whether to interrupt at this candidate point.

    Parameters
    ----------
    topic, speaker_recent_sentences, other_agent_persona, candidate_reason:
        Context for the prompt. ``speaker_recent_sentences`` is truncated
        to the last 3 entries inside :func:`_build_prompt`.
    other_agent_interrupt_tendency:
        Float in ``[0, 1]``. Plan §4.5: this is the canonical injection
        site — the value is rendered into the prompt verbatim.
    config:
        Provides ``judge_temperature``. The temperature is forwarded to
        ``stream_chat`` verbatim.
    llm_stream_fn:
        Optional async-iterable factory replacing
        :func:`app.llm.client.stream_chat`. The shape must match —
        ``fn(model, messages, temperature) -> AsyncIterator[str]``. This
        is the primary test injection point.
    timeout:
        Seconds to wait for the full LLM stream to complete. Default
        :data:`DEFAULT_JUDGE_TIMEOUT` (1.5s per plan).

    Returns
    -------
    (interrupt, reason)
        On any failure (timeout / parse error / LLM exception) returns
        ``(False, "<reason>")`` so the caller can record a verdict
        without raising. The reason string is suitable for direct
        inclusion in a :class:`JudgeVerdict.reason` field.
    """
    from app.llm.client import stream_chat as default_stream_chat

    fn: LLMStreamFn = llm_stream_fn or default_stream_chat
    messages = _build_prompt(
        topic=topic,
        speaker_recent_sentences=speaker_recent_sentences,
        other_agent_persona=other_agent_persona,
        other_agent_interrupt_tendency=other_agent_interrupt_tendency,
        candidate_reason=candidate_reason,
    )

    async def _collect() -> str:
        parts: list[str] = []
        # The stream_chat contract yields ``str`` deltas; some mocks may
        # return ``None`` for empty deltas — guard with truthiness.
        async for tok in fn(
            _judge_model(),
            messages,
            config.judge_temperature,
        ):
            if tok:
                parts.append(tok)
        return "".join(parts)

    try:
        raw = await asyncio.wait_for(_collect(), timeout=timeout)
    except asyncio.TimeoutError:
        logger.warning("judge timed out after %.2fs", timeout)
        return (False, "judge_timeout")
    except LLMError as exc:
        logger.warning("judge LLM error: %s", exc)
        return (False, "judge_llm_error")
    except Exception as exc:
        # Catch-all so the Judge task can keep running. asyncio.CancelledError
        # is NOT a subclass of Exception in Py3.8+ so cancellation propagates.
        logger.exception("judge unexpected error: %s", exc)
        return (False, "judge_error")

    parsed = parse_judge_json(raw)
    if parsed is None:
        logger.warning("judge parse failed; raw=%r", raw[:200])
        return (False, "judge_parse_error")
    return parsed


__all__ = [
    "DEFAULT_JUDGE_MODEL",
    "DEFAULT_JUDGE_TIMEOUT",
    "LLMStreamFn",
    "parse_judge_json",
    "should_interrupt",
]
