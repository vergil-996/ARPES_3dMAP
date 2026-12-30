# -*- coding: utf-8 -*-
"""EDC 瀑布图设置页：自动 / 手动 k 步长。"""
from __future__ import annotations

import weakref
from typing import Any, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from bandscope.ui import theme
from bandscope.ui.plugin_text import PluginText

from .settings_panel import EdcSettingsPanel

SETTINGS_PAGE_ID = "edc_waterfall:settings"
UI_PAGE_OBJECT_NAME = "edc_waterfall_settings_page"


class EdcSettingsPage(QWidget):
    def __init__(self, parent: Optional[QWidget] = None, runtime: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName(UI_PAGE_OBJECT_NAME)
        self.setProperty("i18nScope", "edc_waterfall")
        self._text = getattr(runtime, "text", None) or PluginText()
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

        actions = QHBoxLayout()
        actions.setSpacing(6)
        self.btn_save = QPushButton("保存为新建默认值", self)
        self.btn_save.setObjectName("edc_waterfall_save_defaults_button")
        self.btn_save.setToolTip("把当前设置保存为之后新建瀑布图的默认值（重启后保留）。")
        theme.style_push_button(self.btn_save, "primary")
        self.btn_apply = QPushButton("应用到当前瀑布图", self)
        self.btn_apply.setObjectName("edc_waterfall_apply_current_button")
        self.btn_apply.setToolTip("按当前设置重算已打开的当前 EDC 瀑布图页面。")
        theme.style_push_button(self.btn_apply, "secondary")
        self.btn_revert = QPushButton("恢复已保存", self)
        self.btn_revert.setObjectName("edc_waterfall_revert_button")
        self.btn_revert.setToolTip("丢弃未保存的修改，恢复为上次保存的新建默认值。")
        theme.style_push_button(self.btn_revert, "secondary")
        for button in (self.btn_save, self.btn_apply, self.btn_revert):
            button.setMinimumHeight(32)
            button.setAutoDefault(False)
            actions.addWidget(button)
        actions.addStretch(1)
        self.btn_save.clicked.connect(self._save_defaults)
        self.btn_apply.clicked.connect(self._apply_to_current)
        self.btn_revert.clicked.connect(self._revert_to_saved)
        layout.addLayout(actions)

        self.status_label = QLabel("", self)
        self.status_label.setObjectName("edc_waterfall_settings_status")
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(self.status_label)
        layout.addStretch(1)
        self.destroyed.connect(self._on_destroyed)
        if runtime is not None:
            try:
                runtime.register_settings_page(self)
            except Exception:
                pass

    def sync_from_runtime(self, settings: Any) -> None:
        try:
            self.panel.restore(settings)
        except Exception:
            pass

    def _set_status(self, text: str, **values: Any) -> None:
        try:
            self._text.bind(self.status_label, str(text or ""), **values)
        except RuntimeError:
            pass

    def _on_changed(self, state: dict) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            # 草稿：只更新当前运行设置，不写入「新建默认值」（G6-077）。
            runtime.update_settings(state, persist=False)
            self._set_status("已修改（尚未保存为新建默认值）。")
        except Exception:
            pass

    def _save_defaults(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            runtime.update_settings(self.panel.export_state(), persist=True)
            self._set_status("已保存为新建默认值。")
        except Exception as exc:
            self._set_status("保存设置失败：{error}", error=str(exc))

    def _apply_to_current(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            result = runtime.apply_settings_to_current_page(self.panel.export_state())
        except Exception as exc:
            self._set_status("应用到当前瀑布图失败：{error}", error=str(exc))
            return
        if isinstance(result, dict) and result.get("ok"):
            self._set_status(str(result.get("message") or "已应用到当前瀑布图。"))
        else:
            message = (
                str(result.get("message") or "")
                if isinstance(result, dict)
                else ""
            )
            self._set_status(message or "无法应用到当前瀑布图。")

    def _revert_to_saved(self) -> None:
        runtime = self._runtime
        if self._disposed or runtime is None:
            return
        try:
            runtime.revert_settings()
            self.panel.restore(getattr(runtime, "saved_settings", None) or {})
            self._set_status("已恢复为上次保存的设置。")
        except Exception:
            pass

    def _on_destroyed(self, *_args) -> None:
        self._disposed = True
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            try:
                # 关闭设置页时丢弃未保存的草稿（G6-077）。
                revert = getattr(runtime, "revert_settings", None)
                if callable(revert):
                    revert()
            except Exception:
                pass
            try:
                runtime.unregister_settings_page(self)
            except Exception:
                pass


__all__ = ["EdcSettingsPage", "SETTINGS_PAGE_ID", "UI_PAGE_OBJECT_NAME"];
