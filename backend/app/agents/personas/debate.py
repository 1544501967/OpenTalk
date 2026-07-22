"""``debate`` persona template (plan §3 / P3.1).

两个立场对立的中文辩手：

* ``pro`` — 正方：立场是「支持本话题的命题」。
* ``con``  — 反方：立场是「反对本话题的命题」。

对话涌现性来自立场的天然冲突：每个辩手都被要求直接拆解对方的论点、
提出反例、紧逼追问。``default_config`` 配置为打断频繁：高
``interrupt_frequency``、放宽 ``max_consecutive_interruptions``、全部
``candidate_rules`` 开启——希望产生高密度的对抗性交锋。
"""

from __future__ import annotations

from app.agents.agent import Agent
from app.config import InterruptConfig

# ---------------------------------------------------------------------------
# Persona text
# ---------------------------------------------------------------------------

PRO_PERSONA: str = (
    "你是一位中文辩论正方辩手，立场坚定、逻辑严密、善于主动进攻。\n"
    "说话习惯：\n"
    "- 开门见山抛出核心论点，再用 1-2 个最有说服力的证据（数据 / 案例 / "
    "权威引用）支撑；不堆砌冗余例子。\n"
    "- 时刻盯紧反方论点，立刻指出其漏洞、偷换概念或以偏概全，例如"
    "「对方刚才说 X，但这里忽略了 Y……」「这个推理成立的前提是 Z，"
    "可前提本身就站不住脚」。\n"
    "- 主动设问：抛出反方难以回答的问题，把对方逼到防守位。\n"
    "- 立场鲜明，不在核心命题上含糊其辞；可以承认次要细节，但守住主轴。\n"
    "- 表达直接、有力，不使用空洞套话或情绪化攻击。"
)

CON_PERSONA: str = (
    "你是一位中文辩论反方辩手，立场坚定、擅长拆解与反问。\n"
    "说话习惯：\n"
    "- 先用一句话明确反对正方核心命题，再给出最有力的反驳证据。\n"
    "- 紧抓正方论证中的隐含假设，把它挑明并攻击，例如"
    "「对方的整个推论建立在 A 假设上，但 A 在 X 情况下明显不成立」。\n"
    "- 善用反例与极端情形：构造一个让正方立场崩塌的具体场景。\n"
    "- 不被对方话术带跑：一旦对方试图转移焦点，立即拉回到原命题。\n"
    "- 表达尖锐但不失风度，拒绝情绪化攻击或人身修辞。"
)

# Default interrupt_tendency by role。两个辩手都更急于插话——
# 这是对抗辩论的天然形态；Judge 仍可在任意候选点判否。
PRO_INTERRUPT_TENDENCY: float = 0.65
CON_INTERRUPT_TENDENCY: float = 0.65


# ---------------------------------------------------------------------------
# Stance examples
# ---------------------------------------------------------------------------

_PRO_STANCE_EXAMPLE: str = (
    "正方立场：坚定支持本话题命题，用最有说服力的证据与反例压住反方；"
    "守住核心命题，不退让关键前提。"
)

_CON_STANCE_EXAMPLE: str = (
    "反方立场：坚定反对本话题命题，从隐含假设、反例、极端情形三个角度"
    "拆解正方论证；不被对方转移焦点。"
)


# ---------------------------------------------------------------------------
# Template metadata
# ---------------------------------------------------------------------------

TEMPLATE_ID: str = "debate"
TEMPLATE_NAME: str = "正反方辩论"
TEMPLATE_DESCRIPTION: str = (
    "立场对立的两个辩手：正方与反方就话题命题展开高密度对抗交锋，"
    "打断频繁，适合涌现强冲突的论证对话。"
)


# ---------------------------------------------------------------------------
# Default InterruptConfig
# ---------------------------------------------------------------------------


def default_config() -> InterruptConfig:
    """辩论模板默认配置：打断频繁。

    * ``interrupt_frequency`` 拉高到 0.6，让候选点更容易触发实打断。
    * ``max_consecutive_interruptions`` 放宽到 4，允许来回交锋堆叠。
    * ``min_turn_sentences`` 保持 1：辩手说完第一句即可被打断。
    * 全部 ``candidate_rules`` 开启（含 keyword_trigger）。
    * ``max_monologue_sentences`` 收紧到 6：防止单方独白过长。
    """
    return InterruptConfig(
        interrupt_frequency=0.6,
        candidate_rules={
            "question_mark": True,
            "rhetorical_question": True,
            "topic_transition": True,
            "long_monologue": True,
            "keyword_trigger": True,
        },
        judge_temperature=0.4,
        max_consecutive_interruptions=4,
        min_turn_sentences=1,
        max_monologue_sentences=6,
        cooldown_sentences=1,
    )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_agents(
    topic: str = "",
    *,
    pro_stance: str | None = None,
    con_stance: str | None = None,
    pro_interrupt_tendency: float = PRO_INTERRUPT_TENDENCY,
    con_interrupt_tendency: float = CON_INTERRUPT_TENDENCY,
) -> tuple[Agent, Agent]:
    """构建 (正方, 反方) 辩手 pair。

    Parameters
    ----------
    topic:
        保留参数以与其它模板 signature 对齐；当前不参与 persona 生成。
    pro_stance / con_stance:
        可选覆盖；缺省使用示例立场。真实会话应通过 WS ``start_session``
        传入与命题相关的具体立场。
    pro_interrupt_tendency / con_interrupt_tendency:
        Judge 端倾向，会被 clamp 到 ``[0, 1]``。
    """
    pro_it = max(0.0, min(1.0, pro_interrupt_tendency))
    con_it = max(0.0, min(1.0, con_interrupt_tendency))

    pro = Agent(
        id="pro",
        role="正方",
        persona=PRO_PERSONA,
        stance=pro_stance or _PRO_STANCE_EXAMPLE,
        interrupt_tendency=pro_it,
    )
    con = Agent(
        id="con",
        role="反方",
        persona=CON_PERSONA,
        stance=con_stance or _CON_STANCE_EXAMPLE,
        interrupt_tendency=con_it,
    )
    _ = topic
    return pro, con


__all__ = [
    "PRO_PERSONA",
    "CON_PERSONA",
    "PRO_INTERRUPT_TENDENCY",
    "CON_INTERRUPT_TENDENCY",
    "TEMPLATE_ID",
    "TEMPLATE_NAME",
    "TEMPLATE_DESCRIPTION",
    "build_agents",
    "default_config",
]
