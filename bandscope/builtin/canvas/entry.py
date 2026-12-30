# -*- coding: utf-8 -*-
"""`builtin.canvas` 插件入口：注册 `core.canvas` 服务与离屏画布测试面。"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_SHELL_THEME_CHANGED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EVENT_WORKSPACE_VIEW_CLOSED,
    EXT_CANVAS_TEST_SURFACES,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import (
    AnchorSpec,
    SlotContribution,
    VisibilityPredicate,
)
from bandscope.builtin.canvas.context_menu import (
    create_axes_toggle_widget,
    create_axes_visibility_action,
    create_axis_title_menu,
)
from bandscope.builtin.canvas.curve_zoom_toolbar import (
    create_curve_zoom_reset_button,
    create_curve_zoom_tool,
)
from bandscope.builtin.canvas.service import CanvasService
from bandscope.builtin.canvas.state_facade import (
    CANVAS_STATE_SERVICE,
    CanvasStateFacade,
)
from bandscope.builtin.canvas.test_surfaces import (
    Offscreen2DTestSurfaceProvider,
    Offscreen3DTestSurfaceProvider,
)

__all__ = ["CanvasPlugin"]


def _has_page_view(context) -> bool:
    """1.x 字面条件：只要有页面视图（2D/3D/1D/自定义）就显示该工具按钮。

    v1.28.0 的「显示坐标」开关常驻悬浮工具栏（``canvas_overlay.py:253-256,266-267``），
    没有按视图类型或主页切片态隐藏；只有 2.0 新增的空视图槽不显示。
    """

    kind = str(getattr(context, "view_kind", "") or "")
    return bool(kind) and kind != "empty"


class CanvasPlugin(BandScopePlugin):
    """随附画布插件：激活时注册 `core.canvas`、自测面与主题订阅。"""

    def __init__(self) -> None:
        self._service: Optional[CanvasService] = None
        self._ctx: Optional[PluginContext] = None

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        service = CanvasService(ctx)
        self._service = service
        ctx.register_service(CORE_CANVAS, service, version="2.0")
        # 扩展服务 `builtin.canvas.state`：窄门面只暴露已批准的视图/轴/相机状态
        # 只读与恢复方法（持久化复现与出版快照冻结用），不转发 attach_view /
        # detach_view / set_view_focused / shutdown 等特权方法，也不扩大 core.canvas
        # 冻结契约面。服务 ID 与方法签名见 state_facade.py。
        ctx.register_service(CANVAS_STATE_SERVICE, CanvasStateFacade(service), version="2.0")
        ctx.contribute(EXT_CANVAS_TEST_SURFACES, Offscreen2DTestSurfaceProvider())
        ctx.contribute(EXT_CANVAS_TEST_SURFACES, Offscreen3DTestSurfaceProvider())
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="builtin.canvas:menu_axis_title",
                slot_id="canvas.context_menu",
                anchor=AnchorSpec(relative_to="anchor:ctx.axis_title", position="after"),
                order=10.0,
                when=VisibilityPredicate(view_kinds=("2d", "3d")),
                action_factory=create_axis_title_menu,
            ),
        )
        # 1.x：「显示坐标」仅位于悬浮工具栏，不在视图右键菜单中出现。
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="anchor:tool.axes",
                slot_id="canvas.floating_toolbar",
                order=100.0,
                # 「显示坐标」只在 3D 视图出现（2D / 1D / 自定义页不再提供）。
                when=VisibilityPredicate(view_kinds=("3d",)),
                widget_factory=create_axes_toggle_widget,
            ),
        )
        # 曲线页缩放倍率工具：只在 1D 曲线页与自定义页出现，排在「显示坐标」之后、
        # 切片定标（order=50）之前。槽位从隐藏切换到可见时也须按实际能力启用。
        def zoom_enabled(action: str) -> VisibilityPredicate:
            def supports_action(context: Any) -> bool:
                view_id = context.view_id
                if not view_id or view_id != service.focused_view_id():
                    return False
                return bool((service.curve_zoom_snapshot(view_id) or {}).get(action))

            return VisibilityPredicate(view_kinds=("1d", "custom"), predicate=supports_action)

        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="builtin.canvas:curve_zoom",
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.axes", position="after"),
                order=40.0,
                when=VisibilityPredicate(view_kinds=("1d", "custom")),
                enabled_when=zoom_enabled("can_set_ratio"),
                widget_factory=create_curve_zoom_tool,
            ),
        )
        # 曲线页「回到放大前的视图」：与显示控制插件的 3D 重置项互斥显示，插件之间零调用。
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="builtin.canvas:reset_curve_zoom",
                slot_id="canvas.floating_toolbar",
                anchor=AnchorSpec(relative_to="anchor:tool.reset", position="after"),
                order=10.0,
                when=VisibilityPredicate(view_kinds=("1d", "custom")),
                enabled_when=zoom_enabled("can_reset"),
                widget_factory=create_curve_zoom_reset_button,
            ),
        )
        ctx.subscribe(EVENT_SHELL_THEME_CHANGED, self._on_theme_changed)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_DEACTIVATED, self._on_plugin_deactivated)
        ctx.subscribe(EVENT_WORKSPACE_PAGE_UPDATED, self._on_page_updated)
        ctx.subscribe(EVENT_WORKSPACE_VIEW_CLOSED, self._on_view_closed)

    def _on_theme_changed(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        service = self._service
        if service is None:
            return
        theme_name = ""
        if isinstance(payload, Mapping):
            value = payload.get("theme", payload.get("name", ""))
            if isinstance(value, str):
                theme_name = value
            elif value is not None:
                theme_name = str(value)
        if theme_name:
            service.set_theme(theme_name)

    def _on_plugin_deactivated(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        service = self._service
        if service is None or not isinstance(payload, Mapping):
            return
        plugin_id = str(payload.get("plugin_id") or "").strip()
        if not plugin_id:
            return
        try:
            # 视图生命周期由工作区驱动（卸载/重挂）；画布只释放自己的叠加层、
            # 工具与显示钩子，绝不用旧父控件自行重挂视图。
            service.release_owner(plugin_id, preserve_views=True)
        except Exception:  # noqa: BLE001 - 生命周期清理失败不得打断事件分发
            logger = self._ctx.logger if self._ctx is not None else None
            if logger is not None:
                logger.exception("画布清理停用插件 %s 的资源失败", plugin_id)

    def _on_page_updated(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        service = self._service
        if service is None or not isinstance(payload, Mapping):
            return
        page = payload.get("page")
        if page is None:
            page_id = str(payload.get("page_id") or "").strip()
            if not page_id:
                return
            workspace = None
            try:
                if self._ctx is not None:
                    workspace = self._ctx.get_service(CORE_WORKSPACE, required=False)
            except Exception:
                workspace = None
            getter = getattr(workspace, "get_page", None) if workspace is not None else None
            if callable(getter):
                try:
                    page = getter(page_id)
                except Exception:
                    page = None
        if page is None:
            return
        recompute = payload.get("recompute", True)
        try:
            service.notify_page_updated(page, recompute=bool(recompute))
        except Exception:  # noqa: BLE001 - 页面更新失败不得打断事件分发
            logger = self._ctx.logger if self._ctx is not None else None
            if logger is not None:
                logger.exception("画布转发页面更新失败")

    def _on_view_closed(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        service = self._service
        if service is None or not isinstance(payload, Mapping):
            return
        view_id = str(payload.get("view_id") or "").strip()
        if not view_id:
            return
        reason = str(payload.get("reason") or "view_closed")
        try:
            service.detach_view(view_id, reason=reason)
        except Exception:  # noqa: BLE001
            logger = self._ctx.logger if self._ctx is not None else None
            if logger is not None:
                logger.exception("画布处理视图关闭事件失败（view_id=%s）", view_id)

    def deactivate(self) -> None:
        service = self._service
        self._service = None
        self._ctx = None
        if service is not None:
            service.shutdown()

    def export_state(self) -> Optional[Dict[str, Any]]:
        service = self._service
        if service is None:
            return None
        return {"schema_version": 1, "theme": service.current_theme()}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        service = self._service
        if service is None or not isinstance(state, Mapping):
            return
        theme = state.get("theme")
        if isinstance(theme, str) and theme:
            service.set_theme(theme)
