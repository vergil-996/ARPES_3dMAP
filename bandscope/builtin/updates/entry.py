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

    @property
    def service(self) -> Any:
        return self._service

    def activate(self, ctx: PluginContext) -> None:
        from bandscope.builtin.updates.service import UpdateService

        service = UpdateService(ctx)
        ctx.register_service(CORE_UPDATES, service, version=SERVICE_CONTRACT_VERSION)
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

    def deactivate(self) -> None:
        service = self._service
        self._service = None
        if service is not None:
            try:
                service.shutdown()
            except Exception:
                pass
