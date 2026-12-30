# -*- coding: utf-8 -*-
"""builtin.data 通用设置页：计算后端（Auto / CPU / NVIDIA GPU）。

迁自旧 ui/settings_dialog.py 的「计算与显示 → 计算后端」页：可用模式与 GPU
可用性禁用逻辑保持一致，后端切换直接作用于本插件持有的 core.compute 服务，
并把选择写入插件设置存储（经 settings_store），插件重启/重载后沿用。
"""
from __future__ import annotations

from typing import Any, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QComboBox, QFormLayout, QLabel, QVBoxLayout, QWidget

from bandscope.ui import theme

SETTINGS_PAGE_ID = "builtin.data:settings"
UI_PAGE_OBJECT_NAME = "builtin_data_settings_page"
BACKEND_STATE_KEY = "backend_mode"
BACKEND_MODES = ("Auto", "CPU", "NVIDIA GPU")
GPU_UNAVAILABLE_TEXT = "当前环境无法使用 CuPy/CUDA，Auto 将使用 CPU。"


class DataSettingsPage(QWidget):
    """计算后端设置页：仿旧 SettingsDialog 的后端组合框与 GPU 状态提示。"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        compute: Any = None,
        settings_store: Any = None,
    ) -> None:
        super().__init__(parent)
        self._compute = compute
        self._settings = settings_store
        self.setObjectName(UI_PAGE_OBJECT_NAME)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(12)

        heading = QLabel("数据与计算", self)
        heading.setStyleSheet("font-size: 20px; font-weight: 600;")
        layout.addWidget(heading)
        hint = QLabel("计算后端应用于所有数据源的 CPU / CUDA 后台计算与显示计算。", self)
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {theme.TEXT_2};")
        layout.addWidget(hint)

        form = QFormLayout()
        form.setVerticalSpacing(12)
        self.backend = QComboBox(self)
        self.backend.setObjectName("builtin_data_backend_combo")
        for value in BACKEND_MODES:
            self.backend.addItem(value, value)
        gpu_index = self.backend.findData("NVIDIA GPU")
        gpu_available = self._gpu_available()
        if gpu_index >= 0:
            self.backend.model().item(gpu_index).setEnabled(gpu_available)
            if not gpu_available:
                self.backend.setItemData(gpu_index, GPU_UNAVAILABLE_TEXT, Qt.ToolTipRole)
        mode = self._backend_mode()
        self.backend.setCurrentIndex(self.backend.findData(mode if mode in BACKEND_MODES else "Auto"))
        form.addRow("后端", self.backend)
        layout.addLayout(form)
        self.gpu_label = None
        if not gpu_available:
            self.gpu_label = QLabel(GPU_UNAVAILABLE_TEXT, self)
            self.gpu_label.setWordWrap(True)
            self.gpu_label.setStyleSheet(f"color: {theme.TEXT_3};")
            layout.addWidget(self.gpu_label)
        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet(f"color: {theme.TEXT_3};")
        layout.addWidget(self.status_label)
        layout.addStretch(1)

        self.backend.currentIndexChanged.connect(lambda _: self._on_backend_changed(self.backend.currentData()))
        self._refresh_status()

    # -- 查询 ---------------------------------------------------------------
    def backend_mode(self) -> str:
        return self._backend_mode()

    def _backend_mode(self) -> str:
        getter = getattr(self._compute, "backend_mode", None)
        if callable(getter):
            try:
                value = str(getter())
                if value in BACKEND_MODES:
                    return value
            except Exception:
                pass
        if self._settings is not None:
            try:
                stored = self._settings.get(BACKEND_STATE_KEY)
                if isinstance(stored, str) and stored in BACKEND_MODES:
                    return stored
            except Exception:
                pass
        return "Auto"

    def _gpu_available(self) -> bool:
        checker = getattr(self._compute, "is_cuda_available", None)
        if callable(checker):
            try:
                return bool(checker())
            except Exception:
                return False
        return False

    def _active_backend(self) -> str:
        getter = getattr(self._compute, "active_backend", None)
        if callable(getter):
            try:
                return str(getter())
            except Exception:
                return ""
        return ""

    def _refresh_status(self) -> None:
        active = self._active_backend()
        if active:
            self.status_label.setText(f"当前实际后端：{active}")
        else:
            self.status_label.setText("")

    # -- 交互 ---------------------------------------------------------------
    def _on_backend_changed(self, text: str) -> None:
        mode = str(text or "").strip()
        if mode not in BACKEND_MODES:
            return
        if mode == "NVIDIA GPU" and not self._gpu_available():
            mode = "Auto"
            self._select_mode(mode)
        applied = mode
        if self._compute is not None:
            setter = getattr(self._compute, "set_backend_mode", None)
            if callable(setter):
                try:
                    result = setter(mode)
                    if isinstance(result, str) and result in BACKEND_MODES:
                        applied = result
                except Exception:
                    pass
        if self._settings is not None:
            try:
                self._settings.set(BACKEND_STATE_KEY, applied)
            except Exception:
                pass
        self._select_mode(applied)
        self._refresh_status()

    def _select_mode(self, mode: str) -> None:
        if self.backend.currentData() == mode:
            return
        self.backend.blockSignals(True)
        try:
            self.backend.setCurrentIndex(self.backend.findData(mode))
        finally:
            self.backend.blockSignals(False)


__all__ = [
    "BACKEND_MODES",
    "BACKEND_STATE_KEY",
    "DataSettingsPage",
    "GPU_UNAVAILABLE_TEXT",
    "SETTINGS_PAGE_ID",
    "UI_PAGE_OBJECT_NAME",
]
