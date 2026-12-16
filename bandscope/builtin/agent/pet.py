# -*- coding: utf-8 -*-
"""Agent 状态灯珠（状态栏 anchor:status.agent_pet）。

等价覆盖旧 `ui/agent_pet.py` 的核心状态灯行为：五态映射（空闲/工作中/等待确认/
有新消息/需要检查）、颜色、点击打开 Agent 窗口与右键菜单。不读取宿主控件树。
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from PyQt5 import QtCore, QtWidgets

IDLE = "idle"
WORKING = "working"
WAITING = "waiting"
UNREAD = "unread"
ERROR = "error"

_STATES = {IDLE, WORKING, WAITING, UNREAD, ERROR}
_LABELS = {
    IDLE: "● Agent 空闲",
    WORKING: "● Agent 工作中",
    WAITING: "● Agent 等待确认",
    UNREAD: "● Agent 有新消息",
    ERROR: "● Agent 需要检查",
}
_COLORS = {
    IDLE: "#2e7d32",
    WORKING: "#1565c0",
    WAITING: "#ef6c00",
    UNREAD: "#6a1b9a",
    ERROR: "#c62828",
}
AGENT_PET_OBJECT = "bandscope_agent_pet"


class AgentPet(QtWidgets.QLabel):
    """状态栏灯珠：显示彩色圆点与 Agent 状态文字。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None,
                 open_callback: Optional[Callable[[], Any]] = None) -> None:
        super().__init__(_LABELS[IDLE], parent)
        self._state = IDLE
        self._open_callback = open_callback
        self.setObjectName(AGENT_PET_OBJECT)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setAlignment(QtCore.Qt.AlignCenter)
        self.setProperty("bandscopeAgentPetState", IDLE)
        self._apply_style()

    def set_agent_state(self, state: str, text: Optional[str] = None) -> None:
        value = state if state in _STATES else IDLE
        self._state = value
        self.setText(text or _LABELS[value])
        self.setProperty("bandscopeAgentPetState", value)
        self._apply_style()

    def refresh(self, state: str, detail: str = "") -> None:
        label = _LABELS.get(state, _LABELS[IDLE])
        if detail:
            label = f"{label} · {detail}"[:120]
        self.set_agent_state(state, label)

    def state(self) -> str:
        return self._state

    def lamp_color(self) -> str:
        return _COLORS.get(self._state, _COLORS[IDLE])

    def _apply_style(self) -> None:
        color = self.lamp_color()
        self.setStyleSheet(
            f"QLabel {{ color: {color}; border: 1px solid {color}; border-radius: 9px;"
            " padding: 2px 8px; background: palette(window); }}"
        )
        try:
            self.style().unpolish(self)
            self.style().polish(self)
        except Exception:
            pass

    def set_open_callback(self, callback: Callable[[], Any]) -> None:
        self._open_callback = callback

    def _open(self) -> None:
        if callable(self._open_callback):
            try:
                self._open_callback()
            except Exception:
                pass

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.button() == QtCore.Qt.LeftButton:
            self._open()
            event.accept()
            return
        super().mousePressEvent(event)

    def _menu(self) -> QtWidgets.QMenu:
        menu = QtWidgets.QMenu(self)
        open_action = menu.addAction("打开 Agent 窗口")
        open_action.triggered.connect(lambda _checked=False: self._open())
        hide_action = menu.addAction("隐藏浮标")
        hide_action.triggered.connect(lambda _checked=False: self.hide())
        return menu

    def contextMenuEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._menu().exec_(event.globalPos())


__all__ = ["AgentPet", "IDLE", "WORKING", "WAITING", "UNREAD", "ERROR", "AGENT_PET_OBJECT"]
