# -*- coding: utf-8 -*-
"""builtin.shell 的 Toast 扩展。

复用共享控件库 `bandscope.ui.toast` 的实现；这里只做最小扩展：调用
`super().show()` 后为返回的 Toast 追加可选动作按钮，不复制实现，也不导入
共享模块的下划线私有名字。
"""
from __future__ import annotations

from typing import Callable, List, Optional

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QPushButton

import bandscope.ui.theme as theme
from bandscope.ui.toast import ToastManager as SharedToastManager

__all__ = ["ToastManager"]


class ToastManager(SharedToastManager):
    """共享 ToastManager 的轻量扩展：支持带动作按钮的 Toast。"""

    def __init__(self, parent) -> None:
        super().__init__(parent)
        self._action_buttons: List[QPushButton] = []

    def show(
        self,
        text,
        level: str = "info",
        title=None,
        duration_ms=None,
        *,
        action_label: str = "",
        action_callback: Optional[Callable[[], None]] = None,
    ):
        toast = super().show(str(text), level, title, duration_ms)
        if action_label:
            button = QPushButton(str(action_label), toast)
            button.setCursor(Qt.PointingHandCursor)
            button.setAutoDefault(False)
            button.setMinimumHeight(26)
            theme.style_push_button(button, "secondary")
            button.clicked.connect(
                lambda _checked=False, t=toast, cb=action_callback: self._trigger_action(t, cb)
            )
            layout = toast.layout()
            if layout is not None:
                layout.addWidget(button, 0, Qt.AlignVCenter)
            self._action_buttons.append(button)
        return toast

    @staticmethod
    def _trigger_action(toast, callback: Optional[Callable[[], None]]) -> None:
        dismiss = getattr(toast, "dismiss", None)
        if callable(dismiss):
            dismiss()
        if callable(callback):
            try:
                callback()
            except Exception:
                pass

    def apply_theme(self) -> None:
        alive: List[QPushButton] = []
        for button in list(self._action_buttons):
            try:
                theme.style_push_button(button, "secondary")
                button.setMinimumHeight(26)
                button.setAutoDefault(False)
                alive.append(button)
            except RuntimeError:
                continue
        self._action_buttons = alive

    def clear(self) -> None:
        super().clear()
        self._action_buttons.clear()
