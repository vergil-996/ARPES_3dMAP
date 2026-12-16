# -*- coding: utf-8 -*-
"""Agent 状态灯珠（状态栏 anchor:status.agent_pet）。

等价覆盖旧 `ui/agent_pet.py` 的核心状态灯行为：
- 五态映射（空闲/工作中/等待确认/有新消息/需要检查）、颜色与文字仍供状态栏使用；
- 支持左键拖动并记住位置（写入应用设置 agent/pet_pos，越界自动夹回屏幕）；
- 工作中/等待确认/有新消息时运行呼吸动画（暴露 bandscopeAgentPetPulse 属性）；
- 左键单击打开/恢复 Agent 窗口；右键菜单打开窗口、查看等待确认的会话、折叠/隐藏浮标；
- 不读取宿主控件树。
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, Optional, Tuple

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
_ANIMATED = {WORKING, WAITING, UNREAD}
_POSITION_KEY = "agent/pet_pos"
AGENT_PET_OBJECT = "bandscope_agent_pet"


def _setting_get(store: Any, key: str, default: Any = None) -> Any:
    if store is None:
        return default
    try:
        getter = getattr(store, "get", None)
        if callable(getter) and not hasattr(store, "value"):
            return getter(key, default)
        getter = getattr(store, "value", None)
        if callable(getter):
            return getter(key, default)
    except Exception:
        return default
    return default


def _setting_set(store: Any, key: str, value: Any) -> None:
    if store is None:
        return
    try:
        setter = getattr(store, "set", None)
        if callable(setter) and not hasattr(store, "setValue"):
            setter(key, value)
            return
        setter = getattr(store, "setValue", None)
        if callable(setter):
            setter(key, value)
    except Exception:
        pass


class AgentPet(QtWidgets.QLabel):
    """状态栏灯珠：显示彩色圆点与 Agent 状态文字，可拖动、记忆位置并呼吸动画。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None,
                 open_callback: Optional[Callable[[], Any]] = None, *,
                 settings: Any = None,
                 hide_callback: Optional[Callable[[], Any]] = None,
                 collapse_callback: Optional[Callable[[], Any]] = None,
                 waiting_callback: Optional[Callable[..., Any]] = None) -> None:
        super().__init__(_LABELS[IDLE], parent)
        self._state = IDLE
        self._open_callback = open_callback
        self._hide_callback = hide_callback
        self._collapse_callback = collapse_callback
        self._waiting_callback = waiting_callback
        self._settings = settings
        self._wanted = False
        self._press_pos: Optional[QtCore.QPoint] = None
        self._offset = QtCore.QPoint()
        self._moved = False
        self._phase = 0.0
        self._pulse = 0.0
        self._animation_timer = QtCore.QTimer(self)
        self._animation_timer.setInterval(80)
        self._animation_timer.timeout.connect(self._animate_tick)
        self.setObjectName(AGENT_PET_OBJECT)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setAlignment(QtCore.Qt.AlignCenter)
        self.setProperty("bandscopeAgentPetState", IDLE)
        self.setProperty("bandscopeAgentPetPulse", 0.0)
        self.setAccessibleName("Agent 状态灯")
        self._apply_style()

    # ------------------------------------------------------------------ 状态与颜色
    def set_agent_state(self, state: str, text: Optional[str] = None) -> None:
        value = state if state in _STATES else IDLE
        self._state = value
        self.setText(text or _LABELS[value])
        self.setProperty("bandscopeAgentPetState", value)
        self._apply_style()
        if value in _ANIMATED:
            self.start_animation()
        else:
            self.stop_animation()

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
        border_width = 1 + int(round(self._pulse))
        self.setStyleSheet(
            f"QLabel {{ color: {color}; border: {border_width}px solid {color}; border-radius: 9px;"
            " padding: 2px 8px; background: palette(window); }}"
        )
        try:
            self.style().unpolish(self)
            self.style().polish(self)
        except Exception:
            pass

    # ------------------------------------------------------------------ 动画
    def start_animation(self) -> None:
        if not self._animation_timer.isActive():
            self._animation_timer.start()

    def stop_animation(self) -> None:
        if self._animation_timer.isActive():
            self._animation_timer.stop()
        self._phase = 0.0
        self._pulse = 0.0
        self.setProperty("bandscopeAgentPetPulse", 0.0)

    def is_animating(self) -> bool:
        return bool(self._animation_timer.isActive())

    def animation_phase(self) -> float:
        return float(self._phase)

    def _animate_tick(self) -> None:
        self._phase = (self._phase + 0.25) % 1.0
        self._pulse = (math.sin(self._phase * 2.0 * math.pi) + 1.0) / 2.0
        self.setProperty("bandscopeAgentPetPulse", round(self._pulse, 4))
        self._apply_style()
        self.update()

    # ------------------------------------------------------------------ 位置记忆
    def set_settings_store(self, store: Any) -> None:
        self._settings = store

    def _read_position(self) -> Optional[QtCore.QPoint]:
        raw = _setting_get(self._settings, _POSITION_KEY, None)
        if not raw:
            return None
        try:
            x_text, y_text = str(raw).split(",", 1)
            return QtCore.QPoint(int(x_text), int(y_text))
        except (TypeError, ValueError):
            return None

    def _save_position(self) -> None:
        _setting_set(self._settings, _POSITION_KEY, f"{self.x()},{self.y()}")

    @staticmethod
    def _clamp_point(point: QtCore.QPoint, width: int, height: int) -> QtCore.QPoint:
        screen = None
        try:
            center = point + QtCore.QPoint(max(1, width // 2), max(1, height // 2))
            screen = QtWidgets.QApplication.screenAt(center) or QtWidgets.QApplication.primaryScreen()
        except Exception:
            screen = None
        if screen is None:
            return point
        area = screen.availableGeometry()
        return QtCore.QPoint(
            min(max(point.x(), area.left()), max(area.left(), area.right() - width + 1)),
            min(max(point.y(), area.top()), max(area.top(), area.bottom() - height + 1)),
        )

    def restore_position(self) -> bool:
        saved = self._read_position()
        if saved is None:
            return False
        self.move(self._clamp_point(saved, max(1, self.width()), max(1, self.height())))
        return True

    # ------------------------------------------------------------------ 可见性与回调
    def set_open_callback(self, callback: Callable[[], Any]) -> None:
        self._open_callback = callback

    def set_hide_callback(self, callback: Callable[[], Any]) -> None:
        self._hide_callback = callback

    def set_wanted(self, wanted: bool) -> None:
        self._wanted = bool(wanted)
        if self._wanted:
            self.restore_position()

    def wanted(self) -> bool:
        return bool(self._wanted)

    def _open(self) -> None:
        if callable(self._open_callback):
            try:
                self._open_callback()
            except Exception:
                pass

    def _hide_pet(self) -> None:
        if callable(self._hide_callback):
            try:
                self._hide_callback()
                return
            except Exception:
                pass
        self.hide()

    def _collapse(self) -> None:
        if callable(self._collapse_callback):
            try:
                self._collapse_callback()
                return
            except Exception:
                pass

    def _waiting_sessions(self) -> int:
        if callable(self._waiting_callback):
            try:
                value = self._waiting_callback()
                return int(value or 0)
            except Exception:
                return 0
        return 0

    # ------------------------------------------------------------------ 指针交互
    def mousePressEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.button() == QtCore.Qt.LeftButton:
            self._press_pos = event.globalPos()
            self._offset = event.globalPos() - self.pos()
            self._moved = False
            event.accept()
            return
        if event.button() == QtCore.Qt.RightButton:
            self._menu().exec_(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self._press_pos is None:
            super().mouseMoveEvent(event)
            return
        delta = event.globalPos() - self._press_pos
        limit = QtWidgets.QApplication.startDragDistance()
        if not self._moved and (abs(delta.x()) >= limit or abs(delta.y()) >= limit):
            self._moved = True
        if self._moved:
            self.move(self._clamp_point(event.globalPos() - self._offset,
                                        max(1, self.width()), max(1, self.height())))
        event.accept()

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.button() == QtCore.Qt.LeftButton and self._press_pos is not None:
            moved, self._press_pos = self._moved, None
            if moved:
                self._save_position()
            else:
                self._open()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _menu(self) -> QtWidgets.QMenu:
        menu = QtWidgets.QMenu(self)
        open_action = menu.addAction("打开 Agent 窗口")
        open_action.triggered.connect(lambda _checked=False: self._open())
        waiting = self._waiting_sessions()
        if waiting:
            waiting_action = menu.addAction(f"查看等待确认的会话（{waiting}）")
            waiting_action.triggered.connect(lambda _checked=False: self._open())
        if callable(self._collapse_callback):
            collapse_action = menu.addAction("折叠为浮标")
            collapse_action.triggered.connect(lambda _checked=False: self._collapse())
        hide_action = menu.addAction("隐藏浮标")
        hide_action.triggered.connect(lambda _checked=False: self._hide_pet())
        return menu

    def contextMenuEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._menu().exec_(event.globalPos())


__all__ = [
    "AgentPet", "IDLE", "WORKING", "WAITING", "UNREAD", "ERROR",
    "AGENT_PET_OBJECT",
]
