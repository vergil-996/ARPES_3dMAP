# -*- coding: utf-8 -*-
"""体素蜂群设置页：参数面板与插件运行时同步。"""
from __future__ import annotations

from typing import Any, Optional

from PyQt5.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from bandscope.ui import theme
from bandscope.ui.plugin_text import PluginText

from .settings_panel import SwarmSettingsPanel

SETTINGS_PAGE_ID = "voxel_swarm_intro:settings"
UI_PAGE_OBJECT_NAME = "voxel_swarm_settings_page"


class SwarmSettingsPage(QWidget):
    def __init__(self, parent: Optional[QWidget] = None, runtime: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName(UI_PAGE_OBJECT_NAME)
        self.setProperty("i18nScope", "voxel_swarm_intro")
        self._text = getattr(runtime, "text", None) or PluginText()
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
        self.panel = SwarmSettingsPanel(params, parent=self, text=self._text)
        self.panel.setObjectName("voxel_swarm_settings_panel")
        layout.addWidget(self.panel)

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.btn_save = QPushButton("保存为新建默认值", self)
        self.btn_save.setObjectName("voxel_swarm_save_defaults_button")
        self.btn_save.setToolTip("把当前参数保存为插件级新建默认值（重启后保留）。")
        theme.style_push_button(self.btn_save, "primary")
        self.btn_revert = QPushButton("恢复已保存", self)
        self.btn_revert.setObjectName("voxel_swarm_revert_button")
        self.btn_revert.setToolTip("丢弃未保存的修改，回到上次保存的新建默认值。")
        theme.style_push_button(self.btn_revert, "secondary")
        for button in (self.btn_save, self.btn_revert):
            button.setMinimumHeight(32)
            button.setAutoDefault(False)
            actions.addWidget(button)
        actions.addStretch(1)
        self.btn_save.clicked.connect(self._save_defaults)
        self.btn_revert.clicked.connect(self._revert_to_saved)
        layout.addLayout(actions)

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("voxel_swarm_settings_status")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(self.status_label)
        layout.addStretch(1)
        self.panel.changed.connect(self._on_changed)
        self.destroyed.connect(self._on_destroyed)
        if runtime is not None:
            try:
                runtime.register_settings_page(self)
            except Exception:
                pass

    def _set_status(self, text: str, **values: Any) -> None:
        try:
            self._text.bind(self.status_label, str(text or ""), **values)
        except RuntimeError:
            pass

    def _on_changed(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            # 草稿：改动立即对下一次入场生效，但只在保存后写入新建默认值（G6-085）。
            runtime.update_params(self.panel.params, persist=False)
            self._set_status("已修改（尚未保存为新建默认值）。")
        except Exception:
            pass

    def _save_defaults(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            runtime.update_params(self.panel.params, persist=True)
            self._set_status("已保存为新建默认值。")
        except Exception as exc:
            self._set_status("保存设置失败：{error}", error=str(exc))

    def _revert_to_saved(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            runtime.revert_to_saved()
            self.panel.set_params(getattr(runtime, "params", None))
            self._set_status("已恢复为上次保存的设置。")
        except Exception:
            pass

    def _on_destroyed(self, *_args) -> None:
        self._disposed = True
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            try:
                # 关闭设置页未保存的改动丢弃，回到上次保存的新建默认值（G6-085）。
                revert = getattr(runtime, "revert_to_saved", None)
                if callable(revert):
                    revert()
            except Exception:
                pass
            try:
                runtime.unregister_settings_page(self)
            except Exception:
                pass


__all__ = ["SETTINGS_PAGE_ID", "SwarmSettingsPage", "UI_PAGE_OBJECT_NAME"];
