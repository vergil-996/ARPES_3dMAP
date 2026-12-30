# -*- coding: utf-8 -*-
"""`builtin.updates` 插件入口。

激活时注册 `core.updates` 服务（`UpdateService`）并向 `ext.settings_pages` 贡献
「更新设置」页（分类 `anchor:settings.updates`）。`deactivate()` 停用服务。
"""
from __future__ import annotations

from typing import Any, Optional

from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_UPDATES,
    EXT_SETTINGS_PAGES,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import SettingsPageSpec

PLUGIN_ID = "builtin.updates"


def create_updates_settings_page(parent, ctx):
    service = ctx.get_service(CORE_UPDATES)
    return service.create_settings_page(parent)


class UpdatesPlugin(BandScopePlugin):
    """随附更新服务插件。"""

    def __init__(self) -> None:
        self._service: Optional[Any] = None
        self._controller: Optional[Any] = None

    @property
    def service(self) -> Any:
        return self._service

    @property
    def controller(self) -> Any:
        return self._controller

    def activate(self, ctx: PluginContext) -> None:
        from bandscope.builtin.updates.inventory import discover_installed_plugin_views
        from bandscope.builtin.updates.service import UpdateService

        service = UpdateService(
            ctx,
            installed_plugins_provider=lambda: discover_installed_plugin_views(ctx),
        )
        ctx.register_service(CORE_UPDATES, service, version=SERVICE_CONTRACT_VERSION)
        ctx.subscribe("kernel.storage_ready", service._storage_ready)
        ctx.subscribe("shell.official_package_installed", service._package_installed)
        ctx.contribute(
            EXT_SETTINGS_PAGES,
            SettingsPageSpec(
                page_id="builtin.updates:settings",
                title="更新设置",
                category="anchor:settings.updates",
                factory=create_updates_settings_page,
                order=10.0,
            ),
        )
        self._service = service
        try:
            self._controller = self._start_controller(service)
        except Exception:  # noqa: BLE001 - 更新控制器故障不得阻断首启
            logger = getattr(ctx, "logger", None)
            if logger is not None:
                try:
                    logger.warning("启动更新自动检查控制器失败。", exc_info=True)
                except Exception:
                    pass
            self._controller = None

    @staticmethod
    def _start_controller(service: Any) -> Optional[Any]:
        """仅在存在 QCoreApplication 且非 --smoke 冒烟启动时创建并调度。"""
        try:
            from PyQt5.QtCore import QCoreApplication
        except Exception:  # noqa: BLE001 - 无 Qt 环境不启动自动检查
            return None
        if QCoreApplication.instance() is None:
            return None
        from bandscope.builtin.updates.controller import UpdateController, is_smoke_invocation

        if is_smoke_invocation():
            return None
        controller = UpdateController(service)
        service.attach_controller(controller)
        if not controller.start():
            service.detach_controller(controller)
            controller.shutdown()
            return None
        return controller

    def deactivate(self) -> None:
        controller = self._controller
        service = self._service
        self._controller = None
        self._service = None
        if controller is not None:
            try:
                controller.shutdown()
            except Exception:
                pass
        if service is not None:
            try:
                service.shutdown()
            except Exception:
                pass
