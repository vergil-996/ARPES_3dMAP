# -*- coding: utf-8 -*-
"""EDC 瀑布图设置页：自动 / 手动 k 步长。"""
from __future__ import annotations

import weakref
from typing import Any, Optional

from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget

from bandscope.ui import theme

from .settings_panel import EdcSettingsPanel

SETTINGS_PAGE_ID = "edc_waterfall:settings"
UI_PAGE_OBJECT_NAME = "edc_waterfall_settings_page"


class EdcSettingsPage(QWidget):
    def __init__(self, parent: Optional[QWidget] = None, runtime: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName(UI_PAGE_OBJECT_NAME)
        self._runtime = runtime
        self._disposed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        title = QLabel("EDC 瀑布图设置", self)
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        state = getattr(runtime, "settings", None)
        self.panel = EdcSettingsPanel(state, on_changed=self._on_changed, parent=self)
        self.panel.setObjectName("edc_waterfall_settings_panel")
        layout.addWidget(self.panel)
        layout.addStretch(1)
        self.destroyed.connect(self._on_destroyed)
        if runtime is not None:
            try:
                runtime.register_settings_page(self)
            except Exception:
                pass

    def _on_changed(self, state: dict) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            runtime.update_settings(state)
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


__all__ = ["EdcSettingsPage", "SETTINGS_PAGE_ID", "UI_PAGE_OBJECT_NAME"];
