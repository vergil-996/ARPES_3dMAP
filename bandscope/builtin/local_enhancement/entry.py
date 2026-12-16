# -*- coding: utf-8 -*-
"""builtin.local_enhancement 插件入口。"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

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
    EXT_UI_SLOTS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate

from .controller import LocalEnhancementRuntime
from .registry import register_runtime, unregister_runtime
from .state import DISPLAY_TARGET_ITEM_ID
from .tool import RegionToolProvider
from .widgets import (
    add_region_action_factory,
    copy_color_band_action_factory,
    create_display_target_card,
    delete_region_action_factory,
    paste_color_band_action_factory,
    toggle_lock_action_factory,
)

__all__ = ["LocalEnhancementPlugin", "create_display_target_card", "make_agent_tools"]


def make_agent_tools(runtime: Any):
    """构造局部增强 Agent 工具贡献（handler 为普通可调用闭包）。"""

    def _healthy() -> bool:
        return runtime is not None and not bool(getattr(runtime, "_closed", False))

    def add_handler(_payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "局部增强服务已停用。"}
        region = runtime.add_region()
        if region is None:
            return {"ok": False, "code": "invalid_params", "message": "当前页面不支持新增增强区域。"}
        return {"ok": True, "code": "ok", "region": dict(region)}

    def delete_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "局部增强服务已停用。"}
        body = dict(payload) if isinstance(payload, Mapping) else {}
        region_id = str(body.get("region_id") or "")
        if not region_id:
            return {"ok": False, "code": "invalid_params", "message": "缺少 region_id。"}
        deleted = bool(runtime.delete_region(region_id))
        return {
            "ok": deleted,
            "code": "ok" if deleted else "invalid_params",
            "region_id": region_id,
        }

    def list_handler(_payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "局部增强服务已停用。"}
        state = runtime.card_state() or {}
        return {
            "ok": True,
            "code": "ok",
            "available": bool(state.get("available")),
            "regions": list(state.get("regions") or []),
            "selected_id": state.get("selected_id"),
        }

    def lock_handler(payload=None):
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "局部增强服务已停用。"}
        body = dict(payload) if isinstance(payload, Mapping) else {}
        locked = body.get("locked")
        changed = runtime.toggle_lock(None if locked is None else bool(locked))
        return {"ok": bool(changed), "code": "ok" if changed else "invalid_params"}

    empty_schema = {"type": "object", "properties": {}, "required": []}
    return (
        AgentToolContribution(
            tool_id="builtin.local_enhancement:add_region",
            title="新建局部增强区域",
            description_plain="在当前页面新增一个局部增强区域，写入页面参数并刷新显示对象卡片与叠加层。",
            handler=add_handler,
            parameters_schema=empty_schema,
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("在当前二维/三维页新建局部增强区域",),
        ),
        AgentToolContribution(
            tool_id="builtin.local_enhancement:list_regions",
            title="列出局部增强区域",
            description_plain="返回当前页面可用的局部增强区域列表、选中项与锁定状态。",
            handler=list_handler,
            parameters_schema=empty_schema,
            op_class=AuthorizationClass.READ,
            examples=("查看当前页有哪些增强区域",),
        ),
        AgentToolContribution(
            tool_id="builtin.local_enhancement:delete_region",
            title="删除局部增强区域",
            description_plain="按 region_id 删除当前页面上的局部增强区域。",
            handler=delete_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "region_id": {"type": "string", "description": "要删除的增强区域 ID"}
                },
                "required": ["region_id"],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("删除增强区域 R1",),
        ),
        AgentToolContribution(
            tool_id="builtin.local_enhancement:toggle_lock",
            title="锁定或解锁局部增强范围",
            description_plain="锁定/解锁当前选中局部增强区域的实测范围。",
            handler=lock_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "locked": {"type": "boolean", "description": "省略时切换当前锁定状态"}
                },
                "required": [],
                "additionalProperties": False,
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("锁定当前增强区域的范围",),
        ),
    )


class LocalEnhancementPlugin(BandScopePlugin):
    """随附局部增强插件：Display target 卡片、2D/3D 叠加层与区域编辑工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._runtime: Optional[LocalEnhancementRuntime] = None
        self._providers: list = []

    @property
    def runtime(self) -> Optional[LocalEnhancementRuntime]:
        return self._runtime

    @property
    def tool(self):
        return self._runtime.tool if self._runtime is not None else None

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        data = ctx.get_service(CORE_DATA, required=False)
        canvas = ctx.get_service(CORE_CANVAS, required=False)
        compute = ctx.get_service(CORE_COMPUTE, required=False)
        shell = ctx.get_service(CORE_SHELL, required=False)
        runtime = LocalEnhancementRuntime(
            ctx,
            workspace=workspace,
            data=data,
            canvas=canvas,
            compute=compute,
            shell=shell,
        )
        self._runtime = runtime
        register_runtime(ctx.instance_token, runtime)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=DISPLAY_TARGET_ITEM_ID,
                slot_id="sidebar.right.cards",
                order=15.0,
                when=VisibilityPredicate(view_kinds=("2d", "3d")),
                widget_factory=create_display_target_card,
            ),
        )
        for item_id, order, factory in (
            ("builtin.local_enhancement:menu_add_region", 10.0, add_region_action_factory),
            ("builtin.local_enhancement:menu_delete_region", 20.0, delete_region_action_factory),
            ("builtin.local_enhancement:menu_toggle_lock", 30.0, toggle_lock_action_factory),
            ("builtin.local_enhancement:menu_copy_color_band", 40.0, copy_color_band_action_factory),
            ("builtin.local_enhancement:menu_paste_color_band", 50.0, paste_color_band_action_factory),
        ):
            ctx.contribute(
                EXT_UI_SLOTS,
                SlotContribution(
                    item_id=item_id,
                    slot_id="canvas.context_menu",
                    anchor=AnchorSpec(relative_to="anchor:ctx.enhancement", position="after"),
                    order=order,
                    when=VisibilityPredicate(view_kinds=("2d", "3d")),
                    action_factory=factory,
                ),
            )
        for tool in make_agent_tools(runtime):
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        provider = RegionToolProvider(runtime)
        self._providers.append(provider)
        ctx.contribute(EXT_CANVAS_TOOLS, provider)
        ctx.subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, runtime._on_workspace_focus)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_CREATED, runtime._on_workspace_page_created)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, runtime._on_workspace_page_updated)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, runtime._on_workspace_page_deleted)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, runtime._on_workspace_view_closed)
        ctx.subscribe(EVENT_SHELL_THEME_CHANGED, runtime._on_theme_changed)
        # 契约外插件间事件协作（主题常量见 bandscope/builtin/canvas/service.py）。
        ctx.subscribe("builtin.canvas.context_menu_requested", runtime._on_context_menu_requested)
        ctx.subscribe("builtin.canvas.context_menu_closed", runtime._on_context_menu_closed)
        ctx.subscribe(
            "builtin.display_controls.style_changed",
            runtime._on_display_controls_style_changed,
        )

    def deactivate(self) -> None:
        runtime = self._runtime
        self._runtime = None
        ctx = self._ctx
        self._ctx = None
        if ctx is not None:
            unregister_runtime(ctx.instance_token)
        if runtime is not None:
            runtime.deactivate()
        self._providers = []

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None
