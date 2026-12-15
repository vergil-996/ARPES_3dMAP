# -*- coding: utf-8 -*-
"""builtin.slicing 插件入口：页型、路径工具、工具条动作、底条与命令。"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from PyQt5.QtWidgets import QAction

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_COMPUTE,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_SHELL_THEME_CHANGED,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EXT_AGENT_TOOLS,
    EXT_CANVAS_TOOLS,
    EXT_PAGE_TYPES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate

from .common import (
    COMMAND_GENERATE_PATH,
    COMMAND_SLICE_THREE,
    COMMAND_TOGGLE_PATH,
    SLOT_PATH_SLICE,
    SLOT_PATH_STRIP,
    SLOT_SLICE_XY,
    SLOT_SLICE_XZ,
    SLOT_SLICE_YZ,
)
from .path_tool import PathToolProvider
from .registry import register_runtime, unregister_runtime, runtime_for_context
from .runtime import SlicingRuntime
from .strip import create_path_strip

__all__ = [
    "SlicingPlugin",
    "create_slice_xy_action",
    "create_slice_xz_action",
    "create_slice_yz_action",
    "create_path_slice_action",
    "create_path_strip",
]


def _axis_action(ctx: Any, axis_index: int, text: str):
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    action = QAction(text)
    action.setProperty("slicing_role", "slice")
    action.setToolTip(text)
    action.triggered.connect(
        lambda _checked=False, idx=int(axis_index), rt=runtime: rt.create_axis_slice_from_action(idx)
    )
    return action


def create_slice_xy_action(ctx):
    """canvas.floating_toolbar · anchor:tool.slice_xy 的模块级动作工厂。"""
    return _axis_action(ctx, 2, "XY 切片")


def create_slice_xz_action(ctx):
    """canvas.floating_toolbar · anchor:tool.slice_xz 的模块级动作工厂。"""
    return _axis_action(ctx, 1, "XZ 切片")


def create_slice_yz_action(ctx):
    """canvas.floating_toolbar · anchor:tool.slice_yz 的模块级动作工厂。"""
    return _axis_action(ctx, 0, "YZ 切片")


def create_path_slice_action(ctx):
    """canvas.floating_toolbar · anchor:tool.path_slice 的模块级动作工厂。"""
    runtime = runtime_for_context(ctx)
    if runtime is None:
        return None
    action = QAction("路径")
    action.setProperty("slicing_role", "path_toggle")
    action.setCheckable(True)
    action.setToolTip("折线路径选点：左键落点，双击节点改名，右键菜单生成切片")
    action.triggered.connect(lambda _checked=False, rt=runtime: rt.toggle_path_tool())
    runtime.register_action(action)
    return action


class SlicingPlugin(BandScopePlugin):
    """随附切片插件：轴积分/路径切片页型、路径工具、工具条动作与底条。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[SlicingRuntime] = None

    @property
    def runtime(self) -> Optional[SlicingRuntime]:
        return self._runtime

    @property
    def tool(self):
        return self._runtime.tool if self._runtime is not None else None

    @property
    def axis_provider(self):
        return self._runtime.axis_provider if self._runtime is not None else None

    @property
    def axis_crop_provider(self):
        return self._runtime.axis_crop_provider if self._runtime is not None else None

    @property
    def path_provider(self):
        return self._runtime.path_provider if self._runtime is not None else None

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        data = ctx.get_service(CORE_DATA, required=False)
        canvas = ctx.get_service(CORE_CANVAS, required=False)
        shell = ctx.get_service(CORE_SHELL, required=False)
        compute = ctx.get_service(CORE_COMPUTE, required=False)
        runtime = SlicingRuntime(
            ctx,
            workspace=workspace,
            data=data,
            canvas=canvas,
            shell=shell,
            compute=compute,
        )
        self._runtime = runtime
        register_runtime(ctx.instance_token, runtime)
        for provider in (runtime.axis_provider, runtime.axis_crop_provider, runtime.path_provider):
            ctx.contribute(EXT_PAGE_TYPES, provider)
        ctx.contribute(EXT_CANVAS_TOOLS, PathToolProvider(runtime))
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_SLICE_XY,
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.slice_xy", position="after"),
                order=10.0,
                action_factory=create_slice_xy_action,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_SLICE_XZ,
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.slice_xz", position="after"),
                order=10.0,
                action_factory=create_slice_xz_action,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_SLICE_YZ,
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.slice_yz", position="after"),
                order=10.0,
                action_factory=create_slice_yz_action,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_PATH_SLICE,
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.path_slice", position="after"),
                order=20.0,
                when=VisibilityPredicate(view_kinds=("2d",)),
                action_factory=create_path_slice_action,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_PATH_STRIP,
                slot_id="canvas.bottom_bar",
                anchor=AnchorSpec(relative_to="anchor:bottom.path_strip", position="after"),
                order=10.0,
                widget_factory=create_path_strip,
            ),
        )
        if shell is not None:
            def _slice_three(**kwargs):
                page = None
                source_page_id = kwargs.get("source_page_id")
                if source_page_id and runtime.workspace is not None:
                    page = runtime.workspace.get_page(str(source_page_id))
                return runtime.create_axis_slice((2, 1, 0), source_page=page)

            def _generate_path(**_kwargs):
                return runtime.generate_path_slice()

            def _toggle_path(**_kwargs):
                return runtime.toggle_path_tool()

            for command_id, title, handler in (
                (COMMAND_SLICE_THREE, "生成 XY/XZ/YZ 三向切片", _slice_three),
                (COMMAND_GENERATE_PATH, "由折线选点生成路径切片", _generate_path),
                (COMMAND_TOGGLE_PATH, "开启/退出折线路径选点", _toggle_path),
            ):
                try:
                    disposable = shell.register_command(command_id, title, handler)
                    ctx.track(disposable)
                except Exception:
                    pass
        path_schema = {
            "type": "object",
            "properties": {
                "source_page_id": {
                    "type": "string",
                    "description": "三维来源页 ID（省略时取活动页）",
                }
            },
            "additionalProperties": False,
        }
        for tool in (
            AgentToolContribution(
                tool_id="builtin.slicing:slice_three_directions",
                title="生成 XY/XZ/YZ 三向切片",
                description_plain="按当前三维来源页一次性生成 XY、XZ、YZ 三个轴积分切片页。",
                command_id=COMMAND_SLICE_THREE,
                parameters_schema=path_schema,
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("为当前三维页生成三向切片",),
            ),
            AgentToolContribution(
                tool_id="builtin.slicing:generate_path_slice",
                title="由折线选点生成路径切片",
                description_plain="使用当前二维页面上的折线路径草稿生成路径切片结果页。",
                command_id=COMMAND_GENERATE_PATH,
                parameters_schema={"type": "object", "properties": {}, "required": []},
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("把当前折线路径生成切片页",),
            ),
            AgentToolContribution(
                tool_id="builtin.slicing:toggle_path_selection",
                title="开启或退出折线路径选点",
                description_plain="在当前二维视图上切换折线路径选点工具的激活状态。",
                command_id=COMMAND_TOGGLE_PATH,
                parameters_schema={"type": "object", "properties": {}, "required": []},
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("开启当前页的路径选点",),
            ),
        ):
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, runtime._on_workspace_focus)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_CREATED, runtime._on_workspace_page_created)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, runtime._on_workspace_page_updated)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, runtime._on_workspace_page_deleted)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, runtime._on_workspace_view_closed)
        ctx.subscribe(EVENT_SHELL_THEME_CHANGED, runtime._on_theme_changed)

    def deactivate(self) -> None:
        runtime = self._runtime
        self._runtime = None
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            unregister_runtime(ctx.instance_token)
        if runtime is not None:
            runtime.deactivate()

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None
