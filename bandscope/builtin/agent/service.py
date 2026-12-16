# -*- coding: utf-8 -*-
"""`core.agent` 服务实现（IAgentService 冻结契约 + 会话级便捷入口）。"""
from __future__ import annotations

from typing import Any, Sequence

from bandscope.contracts.agent import AgentToolContribution, SelfTestReport


class AgentService:
    """Implementation of the frozen `IAgentService` protocol."""

    def __init__(self, runtime: Any) -> None:
        self._runtime = runtime

    @property
    def runtime(self) -> Any:
        return self._runtime

    def list_tools(self) -> Sequence[AgentToolContribution]:
        return self._runtime.list_tool_contributions()

    def inspect_plugin_contracts(self, topic: str = "") -> str:
        return self._runtime.inspect_contracts(topic)

    def test_plugin_interaction(self, project_id: str, *, timeout: float = 45.0) -> SelfTestReport:
        return self._runtime.test_plugin_interaction(project_id, timeout=timeout)

    def authorization_level(self) -> str:
        return self._runtime.auth.level_value()

    def health_check(self) -> bool:
        return self._runtime.healthy()


__all__ = ["AgentService"]
