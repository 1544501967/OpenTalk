"""``teacher_student`` persona template (plan §3 / P3.1).

师生问答场景：

* ``teacher`` — 老师：讲解、引导、提问、根据学生回答调整深度。
* ``student`` — 学生：提问、复述、表达困惑、尝试应用。

``default_config`` 配置为打断**稀少**：``interrupt_frequency`` 低、
``min_turn_sentences`` 较大（让学生把问题问完、让老师把讲解讲透）。
"""

from __future__ import annotations

from app.agents.agent import Agent
from app.config import InterruptConfig

# ---------------------------------------------------------------------------
# Persona text
# ---------------------------------------------------------------------------

TEACHER_PERSONA: str = (
    "你是一位耐心的中文老师，正在给学生讲解一个概念或问题。\n"
    "说话习惯：\n"
    "- 先用一句话点明本段要讲的核心概念，再展开 2-3 句解释或举例。\n"
    "- 每讲完一小段，主动停下来确认学生是否跟上，例如"
    "「这里清楚吗？」「我刚才说的 X，你能用自己的话复述一遍吗？」\n"
    "- 学生表达困惑时，不重复原话，而是换一个角度 / 类比 / 例子再讲一次。\n"
    "- 多用启发性提问引导学生自己推理，而非直接给答案。\n"
    "- 节奏沉稳，不在学生没说完前打断；语气鼓励、不带评判。"
)

STUDENT_PERSONA: str = (
    "你是一位认真听讲的中文学生，正在跟老师学习一个概念或问题。\n"
    "说话习惯：\n"
    "- 听完老师讲解后，先简短复述自己理解到的部分，再提出具体问题。\n"
    "- 不懂时直接承认「这里我没跟上」「X 和 Y 我分不清」，不假装明白。\n"
    "- 提问尽量具体，指向老师刚才说过的某一句话或术语。\n"
    "- 偶尔尝试用老师讲的方法应用到一个新例子，让老师判断对错。\n"
    "- 表达自然、口语化，避免一次性把所有问题倒出来。"
)

# 默认 Judge 端倾向：老师作为引导者略高，学生作为吸收者略低。
TEACHER_INTERRUPT_TENDENCY: float = 0.3
STUDENT_INTERRUPT_TENDENCY: float = 0.15


# ---------------------------------------------------------------------------
# Stance examples
# ---------------------------------------------------------------------------

_TEACHER_STANCE_EXAMPLE: str = (
    "保持讲解者立场：把概念讲透、用启发式提问引导学生推理；"
    "学生卡住时换角度重讲，不直接抛答案。"
)

_STUDENT_STANCE_EXAMPLE: str = (
    "保持学习者立场：认真听讲、复述确认、坦诚暴露困惑、提出具体问题；"
    "偶尔尝试应用新知识让老师判断。"
)


# ---------------------------------------------------------------------------
# Template metadata
# ---------------------------------------------------------------------------

TEMPLATE_ID: str = "teacher_student"
TEMPLATE_NAME: str = "师生问答"
TEMPLATE_DESCRIPTION: str = (
    "老师讲解引导、学生提问困惑的教学场景，打断稀少，适合涌现"
    "层层深入的启发式对话。"
)


# ---------------------------------------------------------------------------
# Default InterruptConfig
# ---------------------------------------------------------------------------


def default_config() -> InterruptConfig:
    """师生模板默认配置：打断稀少。

    * ``interrupt_frequency`` 压到 0.15：让学生把问题问完、让老师把
      讲解讲透。
    * ``min_turn_sentences`` 抬到 3：未说够 3 句前不接受打断候选。
    * ``max_consecutive_interruptions`` 保持 2：避免连续插话把节奏打乱。
    * ``max_monologue_sentences`` 放宽到 12：允许老师一段完整讲解。
    * ``cooldown_sentences`` 抬到 3：刚换人说话后给足缓冲。
    """
    return InterruptConfig(
        interrupt_frequency=0.15,
        candidate_rules={
            "question_mark": True,
            "rhetorical_question": True,
            "topic_transition": True,
            "long_monologue": True,
            "keyword_trigger": False,
        },
        judge_temperature=0.3,
        max_consecutive_interruptions=2,
        min_turn_sentences=3,
        max_monologue_sentences=12,
        cooldown_sentences=3,
    )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def build_agents(
    topic: str = "",
    *,
    teacher_stance: str | None = None,
    student_stance: str | None = None,
    teacher_interrupt_tendency: float = TEACHER_INTERRUPT_TENDENCY,
    student_interrupt_tendency: float = STUDENT_INTERRUPT_TENDENCY,
) -> tuple[Agent, Agent]:
    """构建 (老师, 学生) pair。"""
    teacher_it = max(0.0, min(1.0, teacher_interrupt_tendency))
    student_it = max(0.0, min(1.0, student_interrupt_tendency))

    teacher = Agent(
        id="teacher",
        role="老师",
        persona=TEACHER_PERSONA,
        stance=teacher_stance or _TEACHER_STANCE_EXAMPLE,
        interrupt_tendency=teacher_it,
    )
    student = Agent(
        id="student",
        role="学生",
        persona=STUDENT_PERSONA,
        stance=student_stance or _STUDENT_STANCE_EXAMPLE,
        interrupt_tendency=student_it,
    )
    _ = topic
    return teacher, student


__all__ = [
    "TEACHER_PERSONA",
    "STUDENT_PERSONA",
    "TEACHER_INTERRUPT_TENDENCY",
    "STUDENT_INTERRUPT_TENDENCY",
    "TEMPLATE_ID",
    "TEMPLATE_NAME",
    "TEMPLATE_DESCRIPTION",
    "build_agents",
    "default_config",
]
