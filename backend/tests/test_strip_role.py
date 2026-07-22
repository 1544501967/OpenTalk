"""strip_role_prefix 单元测试。

P3.4 修复：P2.3 给 peer turn 注入的【角色】标签会被某些 LLM（如 glm-4-flash）
模仿进自己的输出，污染 transcript content（进而影响下游 TTS）。strip_role_prefix
在 Agent 产出 segment 时剥离开头的【role】标签。这些测试锁定该行为，防回归。
"""
from __future__ import annotations

from app.agents.agent import strip_role_prefix


def test_strips_known_role_tag() -> None:
    assert strip_role_prefix("【嘉宾】大家好！") == "大家好！"


def test_strips_two_char_role_tag() -> None:
    assert strip_role_prefix("【主持人】你好") == "你好"


def test_strips_with_trailing_space() -> None:
    assert strip_role_prefix("【嘉宾】 你好") == "你好"


def test_no_tag_unchanged() -> None:
    assert strip_role_prefix("今天天气不错。") == "今天天气不错。"


def test_mid_sentence_bracket_not_stripped() -> None:
    # 只剥离开头的【角色】标签；句子中间的【】内容必须保留。
    assert strip_role_prefix("关于【某个概念】的讨论") == "关于【某个概念】的讨论"


def test_long_role_tag_within_bound() -> None:
    # 角色名 ≤8 字以内剥离（如【朋友A】【正方辩手】）。
    assert strip_role_prefix("【正方辩手】我认为") == "我认为"


def test_empty_string_unchanged() -> None:
    assert strip_role_prefix("") == ""
