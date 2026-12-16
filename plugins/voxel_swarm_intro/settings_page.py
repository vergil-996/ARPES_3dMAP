# -*- coding: utf-8 -*-
"""体素蜂群设置页：参数面板与插件运行时同步。"""
from __future__ import annotations

from typing import Any, Optional

from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from bandscope.ui import theme

from .settings_panel import SwarmSettingsPanel

SETTINGS_PAGE_ID = "voxel_swarm_intro:settings"
UI_PAGE_OBJECT_NAME = "voxel_swarm_settings_page"


class SwarmSettingsPage(QWidget):
    def __init__(self, parent: Optional[QWidget] = None, runtime: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName(UI_PAGE_OBJECT_NAME)
        self._runtime = runtime
        self._disposed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        title = QLabel("体素蜂群入场设置", self)
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        params = getattr(runtime, "params", None)
        if params is None:
            from .swarm import SwarmParams

            params = SwarmParams()
        self.panel = SwarmSettingsPanel(params, parent=self)
        self.panel.setObjectName("voxel_swarm_settings_panel")
        layout.addWidget(self.panel)
        layout.addStretch(1)
        self.panel.changed.connect(self._on_changed)
        self.destroyed.connect(self._on_destroyed)
        if runtime is not None:
            try:
                runtime.register_settings_page(self)
            except Exception:
                pass

    def _on_changed(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            runtime.update_params(self.panel.params)
        except Exception:
            pass

    def _on_destroyed(self, *_args) -> None:
        self._disposed = True
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            try:
                runtime.unregister_settings_page(self)
            except Exception:
                pass


__all__ = ["SETTINGS_PAGE_ID", "SwarmSettingsPage", "UI_PAGE_OBJECT_NAME"];
