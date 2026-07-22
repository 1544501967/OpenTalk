"""Persona-template registry (plan §3 / P3.1).

每个 ``app.agents.personas.<template>`` 模块都暴露：

* ``TEMPLATE_ID`` / ``TEMPLATE_NAME`` / ``TEMPLATE_DESCRIPTION``
* ``build_agents(topic: str = "") -> tuple[Agent, Agent]``
* ``default_config() -> InterruptConfig``

本模块按 template id dispatch：未知 id 抛 ``ValueError``（与 P1.3
``host_guest.build_agents`` 的现有契约一致），WS 层据此对外报
``ws_protocol_error``。

向后兼容：

* ``app.agents.personas.host_guest.build_agents(template=...)`` 仍保留
  P1.3 时期的 signature 与校验逻辑（``test_agent.py`` 直接调用），不
  经过本 registry。
* 路由 / 新代码（main.py 的 ``ws_session``、``GET /api/templates``、
  eval 脚本）应使用本模块的 :func:`build_agents` / :func:`default_config`
  / :func:`list_templates`。
"""

from __future__ import annotations

from types import ModuleType

from app.agents.agent import Agent
from app.agents.personas import (
    casual_chat,
    debate,
    host_guest,
    teacher_student,
)
from app.config import InterruptConfig

# 注册顺序决定 ``GET /api/templates`` 的展示顺序；host_guest 放第一，
# 与历史默认行为一致。
_REGISTRY: dict[str, ModuleType] = {
    host_guest.TEMPLATE_ID: host_guest,
    debate.TEMPLATE_ID: debate,
    teacher_student.TEMPLATE_ID: teacher_student,
    casual_chat.TEMPLATE_ID: casual_chat,
}


def build_agents(template: str = "host_guest", topic: str = "") -> tuple[Agent, Agent]:
    """按 template id 查表，调用对应模块的 ``build_agents(topic=...)``。

    未知 id 抛 ``ValueError``（与 :func:`host_guest.build_agents` 的
    契约一致）。
    """
    module = _REGISTRY.get(template)
    if module is None:
        raise ValueError(
            f"unknown template: {template!r}. "
            f"Supported: {sorted(_REGISTRY.keys())}"
        )
    return module.build_agents(topic=topic)


def default_config(template: str) -> InterruptConfig:
    """返回指定模板的默认 :class:`InterruptConfig`。"""
    module = _REGISTRY.get(template)
    if module is None:
        raise ValueError(
            f"unknown template: {template!r}. "
            f"Supported: {sorted(_REGISTRY.keys())}"
        )
    return module.default_config()


def list_templates() -> list[dict[str, str]]:
    """按注册顺序返回所有模板的元信息，供 ``GET /api/templates`` 使用。"""
    return [
        {
            "id": m.TEMPLATE_ID,
            "name": m.TEMPLATE_NAME,
            "description": m.TEMPLATE_DESCRIPTION,
        }
        for m in _REGISTRY.values()
    ]


def supported_templates() -> list[str]:
    """返回所有支持的 template id（主要用于测试断言）。"""
    return list(_REGISTRY.keys())


__all__ = [
    "build_agents",
    "default_config",
    "list_templates",
    "supported_templates",
]
