# -*- coding: utf-8 -*-
"""builtin.export 插件入口：注册 core.export、导出器、顶栏/工具条/菜单与 Agent 工具。"""
from __future__ import annotations

import os
from typing import Any, Dict, Mapping, Optional

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.persistence import ExportReceipt
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_EXPORT,
    CORE_SHELL,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_AGENT_TOOLS,
    EXT_EXPORTERS,
    EXT_UI_SLOTS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution

from .exporters import (
    BlenderProjectExporter,
    CalibratedSourceExporter,
    PublicationExporter,
    TabularExporter,
)
from .service import ExportService
from .ui import (
    SLOT_BLENDER_TOOLBAR,
    SLOT_EXPORT_TOOLBAR,
    SLOT_LOAD_BLENDER_RECIPE,
    SLOT_MENU_EXPORT,
    SLOT_TOOL_EXPORT,
    blender_toolbar_widget,
    export_menu_action_factory,
    export_toolbar_widget,
    load_blender_recipe_menu_action,
    open_publication_dialog,
    tool_export_widget,
)

PLUGIN_ID = "builtin.export"
PLUGIN_VERSION = "2.0.0"

COMMAND_EXPORT_PAGE = "builtin.export:export_page"
COMMAND_LIST_FORMATS = "builtin.export:list_formats"
COMMAND_EXPORT_BLENDER_RECIPE = "builtin.export:export_blender_recipe"
COMMAND_OPEN_PUBLICATION_DIALOG = "builtin.export:open_publication_dialog"


class ExportPlugin(BandScopePlugin):
    """随附导出插件。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._service: Optional[ExportService] = None
        self._command_disposables: Dict[str, Any] = {}

    @property
    def service(self) -> Optional[ExportService]:
        return self._service

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        service = ExportService(ctx)
        self._service = service
        ctx.register_service(CORE_EXPORT, service, version=SERVICE_CONTRACT_VERSION)
        for exporter in (
            TabularExporter(),
            PublicationExporter(ctx),
            CalibratedSourceExporter(),
            BlenderProjectExporter(ctx),
        ):
            ctx.contribute(EXT_EXPORTERS, exporter)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_EXPORT_TOOLBAR,
                slot_id="top_toolbar.right",
                anchor=AnchorSpec(relative_to="anchor:tb.export", position="after"),
                order=10.0,
                widget_factory=export_toolbar_widget,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_BLENDER_TOOLBAR,
                slot_id="top_toolbar.right",
                anchor=AnchorSpec(relative_to="anchor:tb.blender", position="after"),
                order=10.0,
                widget_factory=blender_toolbar_widget,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_TOOL_EXPORT,
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.export", position="after"),
                order=10.0,
                widget_factory=tool_export_widget,
            ),
        )
        # 1.x：导出与载入复现配置不在视图右键菜单中（导出在顶栏与悬浮工具条，复现配置在打开/导出入口）。
        ctx.contribute(
            EXT_AGENT_TOOLS,
            AgentToolContribution(
                tool_id="builtin.export:export_page",
                title="导出页面",
                description_plain="按页型声明支持的格式把指定页面导出为表格、出版图、定标数据体或 Blender 工程文件。",
                command_id=COMMAND_EXPORT_PAGE,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "page_id": {"type": "string", "description": "目标页面 ID"},
                        "format_id": {"type": "string", "description": "导出格式 ID"},
                        "target_path": {"type": "string", "description": "内置对话中只填文件名，目录由用户选择。MCP 使用已获准目录内的绝对路径。"},
                        "overwrite": {"type": "boolean", "description": "是否覆盖已有文件"},
                        "scope": {
                            "type": "string",
                            "enum": ["displayed_current", "page_raw", "source_processed", "source_raw"],
                            "description": "可选导出口径（必须属于该格式与当前页允许的交集）",
                        },
                        "allow_skip_missing": {
                            "type": "boolean",
                            "description": "用户确认跳过缺失去噪步骤时设为 true",
                        },
                    },
                    "required": ["page_id", "format_id", "target_path"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.EXPORT,
                examples=("把当前页面导出为 demo.png",),
            ),
        )
        ctx.contribute(
            EXT_AGENT_TOOLS,
            AgentToolContribution(
                tool_id="builtin.export:list_formats",
                title="列出页面导出格式",
                description_plain="读取指定页面类型显式声明的导出格式列表；缺失插件占位页返回空列表。",
                command_id=COMMAND_LIST_FORMATS,
                parameters_schema={
                    "type": "object",
                    "properties": {"page_id": {"type": "string", "description": "目标页面 ID"}},
                    "required": ["page_id"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.READ,
                examples=("查看当前页支持哪些导出格式",),
            ),
        )
        ctx.contribute(
            EXT_AGENT_TOOLS,
            AgentToolContribution(
                tool_id="builtin.export:export_blender_recipe",
                title="导出 Blender 工程伴随配置",
                description_plain="把指定页面导出为 Blender 工程伴随配置文件（Schema 13 兼容形态）。",
                command_id=COMMAND_EXPORT_BLENDER_RECIPE,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "page_id": {"type": "string", "description": "目标页面 ID"},
                        "target_path": {"type": "string", "description": "内置对话中只填文件名，目录由用户选择。MCP 使用已获准目录内的绝对路径。"},
                        "overwrite": {"type": "boolean", "description": "是否覆盖已有文件"},
                    },
                    "required": ["page_id", "target_path"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.EXPORT,
                examples=("把当前页面导出为 Blender 工程配置",),
            ),
        )
        self._ensure_commands()
        ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)

    def _on_kernel_event(self, payload: Any = None) -> None:
        self._ensure_commands()

    def _ensure_commands(self) -> None:
        ctx, service = self._ctx, self._service
        if ctx is None or service is None:
            return
        try:
            shell = ctx.get_service(CORE_SHELL, required=False)
        except Exception:
            shell = None
        if shell is None:
            return

        def _export_page(
            page_id=None,
            format_id=None,
            target_path=None,
            overwrite=False,
            scope=None,
            allow_skip_missing=False,
            **_kwargs,
        ):
            if not page_id or not format_id or not target_path:
                return ExportReceipt(
                    ok=False,
                    code=ErrorCode.INVALID_PARAMS.value,
                    message="export_page 需要 page_id、format_id 与 target_path。",
                )
            return service.export_page(
                str(page_id),
                str(format_id),
                str(target_path),
                overwrite=bool(overwrite),
                scope=str(scope) if scope is not None else None,
                allow_skip_missing=bool(allow_skip_missing),
            )

        def _list_formats(page_id=None, include_details=False, **_kwargs):
            if not page_id:
                return ()
            if include_details:
                return service.describe_formats(str(page_id))
            return service.list_formats(str(page_id))

        def _export_blender_recipe(page_id=None, target_path=None, overwrite=False, **_kwargs):
            if not page_id or not target_path:
                return ExportReceipt(
                    ok=False,
                    code=ErrorCode.INVALID_PARAMS.value,
                    message="export_blender_recipe 需要 page_id 与 target_path。",
                )
            return service.export_page(
                str(page_id), "blender_project", str(target_path), overwrite=bool(overwrite)
            )

        def _open_publication(**_kwargs):
            return open_publication_dialog(ctx)

        for command_id, title, handler in (
            (COMMAND_EXPORT_PAGE, "导出页面", _export_page),
            (COMMAND_LIST_FORMATS, "列出页面导出格式", _list_formats),
            (COMMAND_EXPORT_BLENDER_RECIPE, "导出 Blender 工程伴随配置", _export_blender_recipe),
            (COMMAND_OPEN_PUBLICATION_DIALOG, "打开发布图导出", _open_publication),
        ):
            existing = self._command_disposables.pop(command_id, None)
            if existing is not None:
                try:
                    existing.release()
                except Exception:
                    pass
            try:
                disposable = shell.register_command(command_id, title, handler)
            except Exception:
                continue
            try:
                ctx.track(disposable)
            except Exception:
                pass
            self._command_disposables[command_id] = disposable

    def deactivate(self) -> None:
        for disposable in list(self._command_disposables.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._command_disposables.clear()
        service = self._service
        self._service = None
        self._ctx = None
        if service is not None:
            service.dispose()

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None


__all__ = [
    "COMMAND_EXPORT_BLENDER_RECIPE",
    "COMMAND_EXPORT_PAGE",
    "COMMAND_LIST_FORMATS",
    "COMMAND_OPEN_PUBLICATION_DIALOG",
    "ExportPlugin",
    "PLUGIN_ID",
    "PLUGIN_VERSION",
]
