# -*- coding: utf-8 -*-
"""「二维积分演示」2.0 右侧卡片控件：轴选择、运行、取消与状态。"""
from __future__ import annotations

from typing import Any, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QComboBox, QFrame, QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from bandscope.ui import theme
from bandscope.ui.plugin_text import PluginText

from .analysis import AXIS_CHOICES, AXIS_X, axis_label

AXIS_COMBO_OBJECT_NAME = "integral_demo_axis_combo"
RUN_BUTTON_OBJECT_NAME = "integral_demo_run_button"
CANCEL_BUTTON_OBJECT_NAME = "integral_demo_cancel_button"
STATUS_LABEL_OBJECT_NAME = "integral_demo_status_label"


class IntegralDemoCard(QFrame):
    """卡片只调用运行时对象，不直接触碰宿主内部字段。"""

    def __init__(self, parent: Optional[QWidget] = None, runtime: Any = None) -> None:
        super().__init__(parent)
        self.setObjectName("integral_demo_card")
        self.setProperty("i18nScope", "integral_demo")
        self._text = getattr(runtime, "text", None) or PluginText()
        self._runtime = runtime
        self._disposed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        title = QLabel("二维积分演示", self)
        title.setObjectName("integral_demo_card_title")
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)

        row = QHBoxLayout()
        row.setSpacing(8)
        self.combo_axis = QComboBox(self)
        self.combo_axis.setObjectName(AXIS_COMBO_OBJECT_NAME)
        self.combo_axis.setFixedHeight(28)
        for axis in AXIS_CHOICES:
            self.combo_axis.addItem(axis_label(axis), axis)
        last_axis = getattr(runtime, "last_axis", AXIS_X) if runtime is not None else AXIS_X
        index = self.combo_axis.findData(last_axis)
        self.combo_axis.setCurrentIndex(index if index >= 0 else 0)
        self.combo_axis.setStyleSheet(
            f"QComboBox {{ color: {theme.TEXT_1}; background-color: {theme.BG_3};"
            f" border: 1px solid {theme.BORDER_HEX}; border-radius: 4px; padding: 2px 8px; }}"
        )
        self.combo_axis.currentIndexChanged.connect(self._on_axis_changed)
        row.addWidget(self.combo_axis, 1)

        self.btn_run = QPushButton("分析当前二维结果", self)
        self.btn_run.setObjectName(RUN_BUTTON_OBJECT_NAME)
        self.btn_run.setCursor(Qt.PointingHandCursor)
        self.btn_run.setMinimumHeight(28)
        self.btn_run.clicked.connect(self._on_run)
        row.addWidget(self.btn_run)
        layout.addLayout(row)

        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.btn_cancel = QPushButton("取消", self)
        self.btn_cancel.setObjectName(CANCEL_BUTTON_OBJECT_NAME)
        self.btn_cancel.setCursor(Qt.PointingHandCursor)
        self.btn_cancel.setMinimumHeight(28)
        self.btn_cancel.setEnabled(False)
        self.btn_cancel.clicked.connect(self._on_cancel)
        row2.addWidget(self.btn_cancel)
        row2.addStretch()
        layout.addLayout(row2)

        self.status = QLabel("请选择积分方向后运行。", self)
        self.status.setObjectName(STATUS_LABEL_OBJECT_NAME)
        self.status.setWordWrap(True)
        self.status.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.status)

        self.destroyed.connect(self._on_destroyed)
        if runtime is not None:
            try:
                runtime.register_card(self)
            except Exception:
                pass

    def selected_axis(self) -> str:
        try:
            return str(self.combo_axis.currentData() or AXIS_X)
        except RuntimeError:
            return AXIS_X

    def set_running(self, running: bool) -> None:
        try:
            self.btn_run.setEnabled(not running)
            self.btn_cancel.setEnabled(bool(running))
        except RuntimeError:
            pass

    def set_status(self, message: str, **values: Any) -> None:
        try:
            self._text.bind(self.status, str(message or ""), **values)
        except RuntimeError:
            pass

    def _on_axis_changed(self, _index=None) -> None:
        runtime = self._runtime
        if runtime is None or self._disposed:
            return
        remember = getattr(runtime, "remember_axis", None)
        if callable(remember):
            remember(self.selected_axis())

    def set_axis(self, axis: str) -> None:
        try:
            index = self.combo_axis.findData(str(axis or AXIS_X))
            if index >= 0:
                self.combo_axis.setCurrentIndex(index)
        except RuntimeError:
            pass

    def _on_run(self) -> None:
        runtime = self._runtime
        if runtime is None or self._disposed:
            return
        runtime.run_analysis(self.selected_axis())

    def _on_cancel(self) -> None:
        runtime = self._runtime
        if runtime is None or self._disposed:
            return
        runtime.cancel()

    def _on_destroyed(self, *_args) -> None:
        self._disposed = True
        runtime = self._runtime
        self._runtime = None
        if runtime is not None:
            try:
                runtime.unregister_card(self)
            except Exception:
                pass

    def dispose(self) -> None:
        self._on_destroyed()


__all__ = [
    "AXIS_COMBO_OBJECT_NAME",
    "CANCEL_BUTTON_OBJECT_NAME",
    "IntegralDemoCard",
    "RUN_BUTTON_OBJECT_NAME",
    "STATUS_LABEL_OBJECT_NAME",
];
