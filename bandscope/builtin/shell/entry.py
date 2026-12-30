# -*- coding: utf-8 -*-
"""`builtin.shell` 插件入口。

激活时：
1. 注册 `core.shell` 服务（`ShellService`）；
2. 向 `ui.slot` 贡献外壳自带的顶栏主题开关（填充 `anchor:tb.theme`）与设置按钮
   （填充 `anchor:tb.settings`）；
3. 向 `ext.settings_pages` 贡献插件管理、存储管理与核心服务提供者页面。
所有贡献都由 `PluginContext` 追踪，停用时自动释放；`deactivate()` 关闭主窗口与设置窗口。
"""
from __future__ import annotations

from typing import Optional

from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_SHELL,
    EXT_SETTINGS_PAGES,
    EXT_UI_SLOTS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import AnchorSpec, SettingsPageSpec, SlotContribution

PLUGIN_ID = "builtin.shell"


# --------------------------------------------------------------------------- 模块级工厂
# 贡献项不得携带平台服务的绑定方法；工厂只经传入的贡献方 ctx 获取服务。


def create_theme_switch_widget(parent, ctx):
    service = ctx.get_service(CORE_SHELL)
    return service.make_theme_switch(parent, ctx)


def create_settings_button_widget(parent, ctx):
    service = ctx.get_service(CORE_SHELL)
    return service.make_settings_button(parent, ctx)


def create_language_button(parent, ctx):
    return ctx.get_service(CORE_SHELL).make_language_button(parent)


def create_language_page(parent, ctx):
    return ctx.get_service(CORE_SHELL).make_language_page(parent)


def create_plugin_manager_page(parent, ctx):
    service = ctx.get_service(CORE_SHELL)
    return service.create_plugin_manager_page(parent)


def create_provider_settings_page(parent, ctx):
    service = ctx.get_service(CORE_SHELL)
    return service.create_provider_settings_page(parent)


def create_storage_page(parent, ctx):
    from bandscope.builtin.shell.storage_page import StoragePage
    return StoragePage(ctx.get_service("kernel.storage_admin", required=False), parent)


class ShellPlugin(BandScopePlugin):
    """随附外壳插件。"""

    def __init__(self) -> None:
        self._service: Optional[object] = None

    @property
    def service(self):
        return self._service

    def activate(self, ctx: PluginContext) -> None:
        from bandscope.builtin.shell.service import ShellService

        service = ShellService(ctx)
        ctx.register_service(CORE_SHELL, service, version=SERVICE_CONTRACT_VERSION)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="builtin.shell:language",
                slot_id="top_toolbar.right",
                anchor=AnchorSpec(relative_to="anchor:tb.settings", position="before"),
                widget_factory=create_language_button,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id="builtin.shell:language",
                title="Language",
                category="anchor:settings.general",
                factory=create_language_page,
                order=0.0,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="anchor:tb.theme",
                slot_id="top_toolbar.right",
                order=100.0,
                widget_factory=create_theme_switch_widget,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id="anchor:tb.settings",
                slot_id="top_toolbar.right",
                order=100.0,
                widget_factory=create_settings_button_widget,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id="builtin.shell:plugins",
                title="插件管理",
                category="anchor:settings.plugins",
                factory=create_plugin_manager_page,
                order=10.0,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id="builtin.shell:providers",
                title="核心服务提供者",
                category="anchor:settings.providers",
                factory=create_provider_settings_page,
                order=10.0,
            ),
        )
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id="builtin.shell:storage",
                title="存储管理",
                category="anchor:settings.plugins",
                factory=create_storage_page,
                order=15.0,
            ),
        )
        status_service = None
        admin_service = None
        try:
            status_service = ctx.get_service("kernel.provider_status", required=False)
        except Exception:
            status_service = None
        try:
            admin_service = ctx.get_service("kernel.provider_admin", required=False)
        except Exception:
            admin_service = None
        if status_service is not None or admin_service is not None:
            try:
                from bandscope.builtin.shell.provider_settings import LifecycleProviderAdapter
                from bandscope.kernel.caller import caller_scope

                with caller_scope(PLUGIN_ID, context=ctx):
                    service.bind_provider_admin(
                        LifecycleProviderAdapter(status_service, admin=admin_service)
                    )
            except Exception:
                logger = getattr(ctx, "logger", None)
                if logger is not None:
                    logger.exception("绑定内核核心提供者策略服务失败")
        self._service = service

    def deactivate(self) -> None:
        service = self._service
        self._service = None
        if service is not None:
            try:
                service.shutdown()
            except Exception:
                pass
