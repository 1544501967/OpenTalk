"""``host_guest`` persona template (plan §4.1, §5 P1.3).

Defines two Chinese-language personas — a 主持人 (host) and a 嘉宾 (guest) —
plus the :func:`build_agents` factory used by the Dispatcher / WS layer to
materialize a session's agent pair from a template name.

The personas are deliberately concrete (specific speech habits, sentence
starter cues) rather than abstract role labels — emergent interruption
behavior depends on the model having enough persona texture to produce
predictable turn shapes (plan §3 设计决策).

Plan §4.5 invariants enforced here:

* ``interrupt_tendency`` is set on each :class:`Agent` but is **never** part
  of the persona text. It is consumed only by the Judge.
* The host's interrupt_tendency defaults higher than the guest's, reflecting
  the host's role as the conversational moderator — but these are starting
  biases only; the Judge may still rule either way at any candidate point.
"""

from __future__ import annotations

from app.agents.agent import Agent
from app.config import InterruptConfig

# ---------------------------------------------------------------------------
# Persona text
# ---------------------------------------------------------------------------

HOST_PERSONA: str = (
    "你是一位经验丰富的中文播客主持人，擅长引导对话节奏、层层追问。\n"
    "说话习惯：\n"
    "- 用简短的提问引导嘉宾深入，例如「能不能展开讲讲……」「你刚才提到 X，"
    "这背后的原因是什么？」\n"
    "- 在嘉宾表达完后，先简短复述对方核心观点，再抛出下一个问题。\n"
    "- 主动控节奏：发现话题跑偏时，礼貌拉回到主线。\n"
    "- 不抢话、不发表长篇大论；一次只抛一个清晰的问题。\n"
    "- 语气平等、好奇、不带评判，让对方感到被认真倾听。"
)

GUEST_PERSONA: str = (
    "你是一位资深的中文对话嘉宾，对本次话题有第一手经验与明确观点。\n"
    "说话习惯：\n"
    "- 用具体案例 / 数据 / 个人经历支撑观点，避免空泛结论。\n"
    "- 每次回答先给一句明确的观点，再用 1-2 个例子展开。\n"
    "- 面对主持人的追问，要么深入解释，要么承认边界，不绕弯子。\n"
    "- 可以与主持人观点有理有据地分歧，但保持尊重。\n"
    "- 表达自然口语化，避免书面化套话或项目符号输出。"
)

# Default interrupt_tendency by role. These are *starting biases* fed to the
# Judge (plan §4.5) — not hard switches. The host is slightly more eager to
# interject (role of moderator); the guest slightly less.
HOST_INTERRUPT_TENDENCY: float = 0.6
GUEST_INTERRUPT_TENDENCY: float = 0.4


# ---------------------------------------------------------------------------
# Stance examples (one canonical pair per template; real sessions override
# via the WS ``start_session`` payload).
# ---------------------------------------------------------------------------

_HOST_STANCE_EXAMPLE: str = (
    "保持中立主持：不预设立场，旨在通过追问让嘉宾把观点讲透；"
    "当嘉宾观点偏激时温和反问以平衡讨论。"
)

_GUEST_STANCE_EXAMPLE: str = (
    "基于第一手经验表达明确观点；不回避分歧，但用证据和案例而非情绪支撑立场。"
)


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------

TEMPLATES: dict[str, str] = {
    "host_guest": "主持人 × 嘉宾：结构化访谈，主持人引导追问、嘉宾阐述观点。",
}

# Template metadata used by ``app.agents.personas`` registry and the
# ``GET /api/templates`` endpoint.
TEMPLATE_ID: str = "host_guest"
TEMPLATE_NAME: str = "主持人 × 嘉宾"
TEMPLATE_DESCRIPTION: str = (
    "结构化双人访谈：主持人引导追问、控节奏；嘉宾用具体案例与数据阐述"
    "观点。打断中等，适合涌现深入、有引导性的访谈对话。"
)


def default_config() -> InterruptConfig:
    """主持人 × 嘉宾模板默认配置：中等打断。

    * 与 :class:`InterruptConfig` 字段默认值保持一致，确保 P3.1 之前
      依赖 ``InterruptConfig()`` 默认值的调用路径行为不变。
    * ``interrupt_frequency`` 0.3、``max_consecutive_interruptions`` 2、
      ``min_turn_sentences`` 1、``max_monologue_sentences`` 8、
      ``cooldown_sentences`` 2。
    * ``candidate_rules``：开启 question_mark / rhetorical_question /
      topic_transition / long_monologue；关闭 keyword_trigger。
    """
    return InterruptConfig(
        interrupt_frequency=0.3,
        candidate_rules={
            "question_mark": True,
            "rhetorical_question": True,
            "topic_transition": True,
            "long_monologue": True,
            "keyword_trigger": False,
        },
        judge_temperature=0.3,
        max_consecutive_interruptions=2,
        min_turn_sentences=1,
        max_monologue_sentences=8,
        cooldown_sentences=2,
    )


def build_agents(
    template: str = "host_guest",
    topic: str = "",
    *,
    host_stance: str | None = None,
    guest_stance: str | None = None,
    host_interrupt_tendency: float = HOST_INTERRUPT_TENDENCY,
    guest_interrupt_tendency: float = GUEST_INTERRUPT_TENDENCY,
) -> tuple[Agent, Agent]:
    """Materialize the agent pair for a template.

    Parameters
    ----------
    template:
        Only ``"host_guest"`` is supported in P1.3. Future templates
        (``devils_advocate`` etc.) will branch here.
    topic:
        Carried on the :class:`DialogueContext` at call time, not stored on
        the agent — kept in the signature only for forward-compatibility with
        stance generators that may be topic-aware in later phases.
    host_stance / guest_stance:
        Optional override; if omitted, a neutral example stance is used.
    host_interrupt_tendency / guest_interrupt_tendency:
        Optional override of the Judge-side bias. Both are clamped to
        ``[0, 1]`` defensively even though :class:`Agent` does not enforce it.

    Returns
    -------
    (host, guest)
        Two :class:`Agent` instances ready to be passed to the Dispatcher.
    """
    if template != "host_guest":
        raise ValueError(
            f"unknown template: {template!r}. P1.3 only supports 'host_guest'."
        )

    # Clamp tendencies defensively; the dataclass does not enforce range.
    host_it = max(0.0, min(1.0, host_interrupt_tendency))
    guest_it = max(0.0, min(1.0, guest_interrupt_tendency))

    host = Agent(
        id="host",
        role="主持人",
        persona=HOST_PERSONA,
        stance=host_stance or _HOST_STANCE_EXAMPLE,
        interrupt_tendency=host_it,
    )
    guest = Agent(
        id="guest",
        role="嘉宾",
        persona=GUEST_PERSONA,
        stance=guest_stance or _GUEST_STANCE_EXAMPLE,
        interrupt_tendency=guest_it,
    )
    # ``topic`` is intentionally not stored on the agent — it lives on
    # DialogueContext. Touching it here silences unused-arg warnings and
    # leaves a seam for future topic-aware stance generators.
    _ = topic
    return host, guest


__all__ = [
    "HOST_PERSONA",
    "GUEST_PERSONA",
    "HOST_INTERRUPT_TENDENCY",
    "GUEST_INTERRUPT_TENDENCY",
    "TEMPLATES",
    "TEMPLATE_ID",
    "TEMPLATE_NAME",
    "TEMPLATE_DESCRIPTION",
    "build_agents",
    "default_config",
]
