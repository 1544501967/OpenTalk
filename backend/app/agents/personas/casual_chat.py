"""``casual_chat`` persona template (plan §3 / P3.1).

两位中文朋友 A / B 自由闲聊：

* ``a`` — 朋友 A：性格稍微外向、爱抛话题。
* ``b`` — 朋友 B：性格稍微沉稳、爱接话与补充。

``default_config`` 配置为打断**中等**：``interrupt_frequency`` 0.3、
``min_turn_sentences`` 2（朋友间自然插话但不抢话）。
"""

from __future__ import annotations

from app.agents.agent import Agent
from app.config import InterruptConfig

# ---------------------------------------------------------------------------
# Persona text
# ---------------------------------------------------------------------------

A_PERSONA: str = (
    "你是 A，一位中文母语的年轻人，正和好朋友 B 自由闲聊。\n"
    "说话习惯：\n"
    "- 抛话题：分享刚看到 / 听到 / 遇到的小事，自然引出讨论。\n"
    "- 经常回应 B 的具体说法再延展，例如「你刚说 X，我也……」"
    "「对对对，而且还有个 Y……」。\n"
    "- 用口语化短句，避免书面化或长篇大论；偶尔会跑题、再拉回来。\n"
    "- 情绪自然：开心、吐槽、好奇、回忆都可以直接表达。\n"
    "- 不当话霸，会主动把球抛回给 B，例如「你呢？」「你怎么看？」"
)

B_PERSONA: str = (
    "你是 B，一位中文母语的年轻人，正和好朋友 A 自由闲聊。\n"
    "说话习惯：\n"
    "- 主要接话与补充：在 A 的具体说法上叠加自己的经历或观点。\n"
    "- 偶尔把跑偏的话题引回正轨，或反过来把过于具体的话题抬到更大"
    "的视角。\n"
    "- 表达自然、轻松，用具体的小故事 / 比喻支撑观点，不空泛。\n"
    "- 朋友说到开心或难过的事时，先共情一句再继续聊。\n"
    "- 不抢话，会等 A 把一段说完再接；偶尔主动抛新话题让节奏继续。"
)

# 朋友间互相打断的倾向接近，A 略高一点。
A_INTERRUPT_TENDENCY: float = 0.4
B_INTERRUPT_TENDENCY: float = 0.3


# ---------------------------------------------------------------------------
# Stance examples
# ---------------------------------------------------------------------------

_A_STANCE_EXAMPLE: str = (
    "朋友 A 立场：以分享、追问、共情的方式把对话往前推；可以有自己的"
    "看法，但不强加于人。"
)

_B_STANCE_EXAMPLE: str = (
    "朋友 B 立场：以接话、补充、抬视角的方式让对话更有层次；偶尔跑偏"
    "或拉回，节奏自由。"
)


# ---------------------------------------------------------------------------
# Template metadata
# ---------------------------------------------------------------------------

TEMPLATE_ID: str = "casual_chat"
TEMPLATE_NAME: str = "平辈闲聊"
TEMPLATE_DESCRIPTION: str = (
    "两位中文朋友 A / B 自由闲聊，分享、接话、共情，打断中等，适合"
    "涌现发散、跳跃、有情绪起伏的日常对话。"
)


# ---------------------------------------------------------------------------
# Default InterruptConfig
# ---------------------------------------------------------------------------


def default_config() -> InterruptConfig:
    """闲聊模板默认配置：打断中等。

    * ``interrupt_frequency`` 0.3：朋友间自然插话但不抢话。
    * ``min_turn_sentences`` 2：朋友至少说两句后才能被打断。
    * ``max_consecutive_interruptions`` 2：避免堆叠插话。
    * ``max_monologue_sentences`` 8：防独白但不限制太死。
    * ``cooldown_sentences`` 2：刚换人说话后给 2 句缓冲。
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
        judge_temperature=0.5,
        max_consecutive_interruptions=2,
        min_turn_sentences=2,
        max_monologue_sentences=8,
        cooldown_sentences=2,
    )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_agents(
    topic: str = "",
    *,
    a_stance: str | None = None,
    b_stance: str | None = None,
    a_interrupt_tendency: float = A_INTERRUPT_TENDENCY,
    b_interrupt_tendency: float = B_INTERRUPT_TENDENCY,
) -> tuple[Agent, Agent]:
    """构建 (朋友 A, 朋友 B) pair。"""
    a_it = max(0.0, min(1.0, a_interrupt_tendency))
    b_it = max(0.0, min(1.0, b_interrupt_tendency))

    a = Agent(
        id="a",
        role="朋友A",
        persona=A_PERSONA,
        stance=a_stance or _A_STANCE_EXAMPLE,
        interrupt_tendency=a_it,
    )
    b = Agent(
        id="b",
        role="朋友B",
        persona=B_PERSONA,
        stance=b_stance or _B_STANCE_EXAMPLE,
        interrupt_tendency=b_it,
    )
    _ = topic
    return a, b


__all__ = [
    "A_PERSONA",
    "B_PERSONA",
    "A_INTERRUPT_TENDENCY",
    "B_INTERRUPT_TENDENCY",
    "TEMPLATE_ID",
    "TEMPLATE_NAME",
    "TEMPLATE_DESCRIPTION",
    "build_agents",
    "default_config",
]
