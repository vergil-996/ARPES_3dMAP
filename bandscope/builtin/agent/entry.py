# -*- coding: utf-8 -*-
"""builtin.agent 插件入口：注册 core.agent、界面贡献、Agent 工具与本地 MCP 桥接。"""
from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, Disposable, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_EXPORT,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_AGENT_TOOLS,
    EXT_SETTINGS_PAGES,
    EXT_UI_SLOTS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import SettingsPageSpec, SlotContribution, VisibilityPredicate

from .registry import register_runtime, unregister_runtime
from .runtime import AgentRuntime, _receipt_dict
from .service import AgentService
from .ui import (
    create_agent_pet_widget,
    create_agent_settings_page,
    create_agent_toolbar_button,
)

PLUGIN_ID = "builtin.agent"
COMMAND_OPEN_PANEL = "builtin.agent:open_panel"

SLOT_AGENT_BUTTON = "anchor:tb.agent"
SLOT_AGENT_PET = "anchor:status.agent_pet"
SETTINGS_PAGE_ID = "builtin.agent:settings"
EVENT_SHELL_WINDOW_CLOSING = "shell.window_closing"


def _make_contribution(
    tool_id: str,
    title: str,
    description: str,
    handler: Any,
    *,
    op_class: AuthorizationClass = AuthorizationClass.READ,
    parameters_schema: Optional[Mapping[str, Any]] = None,
    examples: tuple = (),
) -> AgentToolContribution:
    return AgentToolContribution(
        tool_id=tool_id,
        title=title,
        description_plain=description,
        handler=handler,
        parameters_schema=dict(parameters_schema or {"type": "object", "properties": {}, "required": []}),
        op_class=op_class,
        examples=examples,
    )


def build_agent_tool_contributions(runtime: AgentRuntime) -> List[AgentToolContribution]:
    """The builtin.agent dynamic tool catalog contributions (registered via agent.tools)."""

    def inspect_handler(payload=None):
        topic = str((payload or {}).get("topic") or "")
        return {"ok": True, "text": runtime.inspect_contracts(topic)}

    def selftest_handler(payload=None):
        body = payload or {}
        project_id = str(body.get("project_id") or "").strip()
        if not project_id:
            return {"ok": False, "error_code": "invalid_arguments", "message": "需要 project_id。"}
        timeout = float(body.get("timeout", 45.0) or 45.0)
        report = runtime.test_plugin_interaction(project_id, timeout=timeout)
        payload_out = report.to_dict()
        payload_out["ok"] = bool(report.passed)
        payload_out["error_code"] = "" if report.passed else "selftest_failed"
        return payload_out

    def open_blank_handler(payload=None):
        workspace = runtime.workspace
        if workspace is None:
            return {"ok": False, "error_code": "input_unavailable", "message": "工作区服务不可用。"}
        activate = bool((payload or {}).get("activate", True))
        return _receipt_dict(workspace.open_empty_view(activate=activate))

    def copy_view_handler(payload=None):
        workspace = runtime.workspace
        if workspace is None:
            return {"ok": False, "error_code": "input_unavailable", "message": "工作区服务不可用。"}
        body = payload or {}
        page_id = body.get("page_id")
        return _receipt_dict(
            workspace.duplicate_page(
                str(page_id) if page_id else None,
                open_view=bool(body.get("open_view", True)),
                activate=bool(body.get("activate", True)),
                title=body.get("title") or None,
            )
        )

    def list_sessions_handler(payload=None):
        return {"ok": True, "sessions": runtime.list_sessions_summary()}

    def create_session_handler(payload=None):
        body = payload or {}
        session = runtime.create_session(
            str(body.get("title") or "新对话"),
            work_mode=str(body.get("work_mode") or "analysis"),
            activate=bool(body.get("activate", True)),
        )
        return {"ok": True, "session_id": session.id, "title": session.title}

    return [
        _make_contribution(
            "builtin.agent:inspect_plugin_contracts",
            "查询插件契约",
            "实时读取 bandscope/contracts/、槽位/锚点表与范例，生成 2.0 插件开发参考。",
            inspect_handler,
            parameters_schema={"type": "object", "properties": {"topic": {"type": "string"}}, "required": []},
            examples=("查询 slots 锚点", "查看 examples 范例"),
        ),
        _make_contribution(
            "builtin.agent:test_plugin_interaction",
            "运行离屏交互自测",
            "在离屏子进程运行工程 tests/selftest.json 与 tests/ui_selftest.py 并返回结构化报告。",
            selftest_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "project_id": {"type": "string"},
                    "timeout": {"type": "number", "minimum": 1, "maximum": 300},
                },
                "required": ["project_id"],
            },
            examples=("离屏自测我的插件工程",),
        ),
        _make_contribution(
            "builtin.agent:open_blank_view",
            "新增空白视图",
            "调用工作区 Level 1 空白视图槽（不进页面树，满 6 格返回 view_limit）。",
            open_blank_handler,
            op_class=AuthorizationClass.SENSITIVE,
            parameters_schema={
                "type": "object",
                "properties": {"activate": {"type": "boolean"}},
                "required": [],
            },
            examples=("在左侧新增一个空白视图",),
        ),
        _make_contribution(
            "builtin.agent:copy_view",
            "复制当前视图",
            "调用工作区 duplicate_page 复制独立页面状态并打开视图（共享只读输入）。",
            copy_view_handler,
            op_class=AuthorizationClass.SENSITIVE,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_id": {"type": "string"},
                    "open_view": {"type": "boolean"},
                    "activate": {"type": "boolean"},
                    "title": {"type": "string"},
                },
                "required": [],
            },
            examples=("复制当前视图",),
        ),
        _make_contribution(
            "builtin.agent:list_sessions",
            "列出 Agent 会话",
            "列出当前窗口内与已保存的并行 Agent 会话（不含密钥与模型数据）。",
            list_sessions_handler,
            parameters_schema={"type": "object", "properties": {}, "required": []},
        ),
        _make_contribution(
            "builtin.agent:create_session",
            "新建 Agent 会话",
            "新建一个并行 Agent 会话；各会话独立保存目标绑定、工作模式与工程绑定。",
            create_session_handler,
            op_class=AuthorizationClass.PROJECT_EDIT,
            parameters_schema={
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "work_mode": {"type": "string", "enum": ["analysis", "authoring"]},
                    "activate": {"type": "boolean"},
                },
                "required": [],
            },
        ),
    ]


class AgentPlugin(BandScopePlugin):
    """随附 Agent 2.0 插件。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[AgentRuntime] = None
        self._service: Optional[AgentService] = None
        self._command_disposables: Dict[str, Any] = {}
        self._mcp_handler: Optional[Any] = None

    @property
    def runtime(self) -> Optional[AgentRuntime]:
        return self._runtime

    @property
    def service(self) -> Optional[AgentService]:
        return self._service

    def bind_trial_manager(self, manager: Any) -> bool:
        """Host integration hook: inject the kernel's sealed trial host (facade) for gated hot-load.

        内核注入的是封口门面（只暴露 status / load / reload / restore_previous / end），
        不是带公开 ``.kernel`` 的 ``TrialManager`` 本体（Merge Gate 4 首轮审查 B2）。
        """
        runtime = self._runtime
        if runtime is None:
            return False
        runtime.projects.trial.bind(manager)
        return True

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        workspace = self._optional(ctx, CORE_WORKSPACE)
        data = self._optional(ctx, CORE_DATA)
        canvas = self._optional(ctx, CORE_CANVAS)
        shell = self._optional(ctx, CORE_SHELL)
        compute = self._optional(ctx, CORE_COMPUTE)
        persistence = self._optional(ctx, CORE_PERSISTENCE)
        export = self._optional(ctx, CORE_EXPORT)
        runtime = AgentRuntime(
            ctx,
            workspace=workspace,
            data=data,
            canvas=canvas,
            shell=shell,
            compute=compute,
            persistence=persistence,
            export=export,
        )
        self._runtime = runtime
        register_runtime(ctx.instance_token, runtime)
        service = AgentService(runtime)
        self._service = service
        ctx.register_service("core.agent", service, version=SERVICE_CONTRACT_VERSION)

        # UI contributions: top toolbar button, statusbar pet, settings page.
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_AGENT_BUTTON,
                slot_id="top_toolbar.right",
                order=50.0,
                widget_factory=create_agent_toolbar_button,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_AGENT_PET,
                slot_id="statusbar.right",
                order=50.0,
                widget_factory=create_agent_pet_widget,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id=SETTINGS_PAGE_ID,
                title="Agent 设置",
                category="anchor:settings.agent",
                factory=create_agent_settings_page,
                order=10.0,
            ),
        )
        for item in build_agent_tool_contributions(runtime):
            ctx.contribute(EXT_AGENT_TOOLS, item)
        self._ensure_commands()
        try:
            ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
            ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
            ctx.subscribe(EVENT_SHELL_WINDOW_CLOSING, self._on_shell_window_closing)
        except Exception:
            pass
        try:
            runtime.bind_mcp_bootstrap()
            self._mcp_handler = runtime.mcp_handler_unregister
        except Exception:
            self._mcp_handler = None

    def _optional(self, ctx: PluginContext, service_id: str) -> Any:
        try:
            return ctx.get_service(service_id, required=False)
        except Exception:
            return None

    def _on_kernel_event(self, _payload: Any = None) -> None:
        self._ensure_commands()

    def _on_shell_window_closing(self, _payload: Any = None) -> None:
        runtime = self._runtime
        if runtime is not None:
            runtime.close_panel()

    def _ensure_commands(self) -> None:
        ctx, runtime = self._ctx, self._runtime
        if ctx is None or runtime is None:
            return
        shell = self._optional(ctx, CORE_SHELL)
        if shell is None:
            return
        existing = self._command_disposables.pop(COMMAND_OPEN_PANEL, None)
        if existing is not None:
            try:
                existing.release()
            except Exception:
                pass
        try:
            disposable = shell.register_command(
                COMMAND_OPEN_PANEL,
                "打开 BandScope Agent",
                lambda **kwargs: runtime.open_panel(),
            )
        except Exception:
            return
        try:
            ctx.track(disposable)
        except Exception:
            pass
        self._command_disposables[COMMAND_OPEN_PANEL] = disposable

    def deactivate(self) -> None:
        for disposable in list(self._command_disposables.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._command_disposables.clear()
        runtime = self._runtime
        self._runtime = None
        service = self._service
        self._service = None
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            unregister_runtime(ctx.instance_token)
        if runtime is not None:
            runtime.close()

    def export_state(self) -> Optional[Dict[str, Any]]:
        runtime = self._runtime
        if runtime is None:
            return {"schema_version": 1}
        return {"schema_version": 1, "runtime": runtime.export_state()}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        runtime = self._runtime
        if runtime is None or not isinstance(state, Mapping):
            return
        inner = state.get("runtime")
        if isinstance(inner, Mapping):
            runtime.restore_state(inner)


__all__ = ["AgentPlugin", "build_agent_tool_contributions"]
