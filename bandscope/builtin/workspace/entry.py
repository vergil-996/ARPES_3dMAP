# -*- coding: utf-8 -*-
"""``builtin.workspace`` 插件入口：注册 ``core.workspace`` 与两个外壳区域。

- 服务：``PluginContext.register_service("core.workspace", ...)``；
- 结构区域：向 ``ext.shell_regions`` 贡献 ``region.left.pages``（页面树 + 数据源切换）
  与 ``region.center.views``（6 格视图网格）；
- 主题：订阅 ``shell.theme_changed``，把主题切换转发给自建区域控件。

所有注册句柄由 ``PluginContext`` 追踪；插件停用时先调用 :meth:`WorkspaceService.dispose`
卸载渲染面并释放控件，内核随后按 LIFO 逆序释放服务与扩展点句柄。
"""
from __future__ import annotations

from typing import Optional

from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_WORKSPACE,
    EVENT_DATA_SOURCE_LOADED,
    EVENT_DATA_SOURCE_UNLOADED,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_SHELL_THEME_CHANGED,
    EXT_SHELL_REGIONS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.services import EXT_UI_SLOTS
from bandscope.contracts.ui import RegionContribution, SlotContribution, VisibilityPredicate

from .service import CANVAS_VIEW_RENDERED_TOPIC, WorkspaceService


def create_left_region(parent, ctx):
    service = ctx.get_service(CORE_WORKSPACE)
    return service.create_left_region(parent)


def create_center_region(parent, ctx):
    service = ctx.get_service(CORE_WORKSPACE)
    return service.create_center_region(parent)


def create_source_switcher_widget(parent, ctx):
    """顶栏唯一数据源入口：0 源隐藏 / 1 源只读徽标 / 2+ 可编辑 SourceSwitcher。"""
    service = ctx.get_service(CORE_WORKSPACE)
    return service.create_source_switcher_widget(parent)


class WorkspacePlugin(BandScopePlugin):
    """随附工作区插件。"""

    def __init__(self) -> None:
        self._service: Optional[WorkspaceService] = None
        self._ctx: Optional[PluginContext] = None

    @property
    def service(self) -> Optional[WorkspaceService]:
        return self._service

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        service = WorkspaceService(ctx)
        self._service = service
        ctx.register_service(CORE_WORKSPACE, service, version=SERVICE_CONTRACT_VERSION)
        ctx.contribute(
            EXT_SHELL_REGIONS,
            RegionContribution(
                region_id="region.left.pages",
                factory=create_left_region,
                order=100.0,
            ),
        )
        ctx.contribute(
            EXT_SHELL_REGIONS,
            RegionContribution(
                region_id="region.center.views",
                factory=create_center_region,
                order=100.0,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="anchor:tb.source_switcher",
                slot_id="top_toolbar.left",
                order=110.0,
                when=VisibilityPredicate(has_source=True),
                widget_factory=create_source_switcher_widget,
            ),
        )
        ctx.subscribe(EVENT_SHELL_THEME_CHANGED, service._on_theme_changed)
        ctx.subscribe(EVENT_DATA_SOURCE_LOADED, service._on_data_source_loaded)
        ctx.subscribe(EVENT_DATA_SOURCE_UNLOADED, service._on_data_source_unloaded)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, service._on_kernel_plugin_activated)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_DEACTIVATED, service._on_kernel_plugin_deactivated)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, service._on_kernel_plugin_reloaded)
        ctx.subscribe(CANVAS_VIEW_RENDERED_TOPIC, service._on_canvas_view_rendered)

    def deactivate(self) -> None:
        service = self._service
        if service is not None:
            service.dispose()
        self._service = None
        self._ctx = None
