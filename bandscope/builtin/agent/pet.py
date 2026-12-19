# -*- coding: utf-8 -*-
"""Agent 状态栏指示灯（statusbar.right · anchor:status.agent_pet）。

视觉与左侧主状态标签（「● 就绪」/「● 计算中」）保持一致：
- 无外边框、透明底，圆点 + 10px 文字，悬停时仅出现克制的浅底反馈；
- 空闲常亮（鼠尾草绿）、工作中呼吸灯（雾蓝，2.2s 平滑正弦透明度）、
  等待确认/待恢复常亮（主题 WARNING 琥珀）、有新消息常亮（柔薰衣草）、
  需要检查常亮（主题 DANGER 玫瑰/暗红）；
- 呼吸仅作用于圆点，文字保持稳定；深/浅主题切换时自动刷新配色；
- 左键单击打开/聚焦 Agent 窗口；右键菜单提供打开与查看待确认会话。
"""
from __future__ import annotations

import math
from typing import Any, Callable, Dict, Optional

from PyQt5 import QtCore, QtGui, QtWidgets, sip

IDLE = "idle"
WORKING = "working"
WAITING = "waiting"
UNREAD = "unread"
ERROR = "error"

_STATES = {IDLE, WORKING, WAITING, UNREAD, ERROR}
_ANIMATED = {WORKING}
_LABELS: Dict[str, str] = {
    IDLE: "Agent 空闲",
    WORKING: "Agent 工作中",
    WAITING: "Agent 等待确认",
    UNREAD: "Agent 有新消息",
    ERROR: "Agent 需要检查",
}
_PALETTES: Dict[str, Dict[str, str]] = {
    "dark": {
        IDLE: "#7FB093",     # 柔和鼠尾草绿（常亮）
        WORKING: "#7DA8D6",  # 雾蓝（呼吸）
        WAITING: "#D1B779",  # 与 theme.WARNING 一致的暖琥珀
        UNREAD: "#A799CC",   # 柔薰衣草灰
        ERROR: "#E8A1A7",    # 与 theme.DANGER 一致的柔玫瑰
    },
    "light": {
        IDLE: "#3D7A57",     # 沉稳森林鼠尾草绿（常亮）
        WORKING: "#2F669E",  # 钢蓝（呼吸）
        WAITING: "#9C702E",  # 与 theme.WARNING 一致的赭琥珀
        UNREAD: "#6B589B",   # 低饱和梅紫
        ERROR: "#B7555E",    # 与 theme.DANGER 一致的暗红
    },
}

_DOT_DIAMETER = 6.0
_BREATHE_INTERVAL_MS = 50
_BREATHE_CYCLE_SEC = 2.2
_BREATHE_PHASE_STEP = (_BREATHE_INTERVAL_MS / 1000.0) / _BREATHE_CYCLE_SEC
_BREATHE_MIN_ALPHA = 0.28

AGENT_PET_OBJECT = "bandscope_agent_pet"


def label_for_state(state: str) -> str:
    return _LABELS.get(state, _LABELS[IDLE])


def _strip_dot_prefix(text: str) -> str:
    value = str(text or "").strip()
    if value.startswith("●"):
        return value[1:].lstrip()
    return value


def _current_theme_name() -> str:
    try:
        from bandscope.ui import theme

        name = str(theme.current_theme() or "dark").lower()
        return name if name in _PALETTES else "dark"
    except Exception:
        return "dark"


def _hover_bg_color() -> str:
    try:
        from bandscope.ui import theme

        return str(theme.PALETTES[theme.current_theme()]["ACCENT_SOFT"])
    except Exception:
        return "rgba(255, 255, 255, 0.075)"


class _StatusDot(QtWidgets.QWidget):
    """抗锯齿状态圆点，呼吸动画仅更新此控件透明度。"""

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self._color = QtGui.QColor(_PALETTES["dark"][IDLE])
        self._alpha = 1.0
        self.setFixedSize(8, 12)
        self.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents, True)

    def set_color(self, color_hex: str) -> None:
        self._color = QtGui.QColor(color_hex)
        self.update()

    def set_alpha(self, alpha: float) -> None:
        clamped = max(0.0, min(1.0, float(alpha)))
        if abs(clamped - self._alpha) < 1e-4:
            return
        self._alpha = clamped
        self.update()

    def alpha(self) -> float:
        return self._alpha

    def paintEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        del event
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
        color = QtGui.QColor(self._color)
        color.setAlphaF(self._alpha)
        painter.setPen(QtCore.Qt.NoPen)
        painter.setBrush(color)
        cx = self.width() / 2.0
        cy = self.height() / 2.0
        r = _DOT_DIAMETER / 2.0
        painter.drawEllipse(QtCore.QPointF(cx, cy), r, r)
        painter.end()


class AgentPet(QtWidgets.QWidget):
    """状态栏 Agent 状态指示器：无边框圆点 + 文字，工作中圆点呼吸。"""

    def __init__(
        self,
        parent: Optional[QtWidgets.QWidget] = None,
        open_callback: Optional[Callable[[], Any]] = None,
        *,
        waiting_callback: Optional[Callable[..., Any]] = None,
    ) -> None:
        super().__init__(parent)
        self._state = IDLE
        self._open_callback = open_callback
        self._waiting_callback = waiting_callback
        self._pressed = False
        self._phase = 0.0
        self._pulse = 1.0

        self._animation_timer = QtCore.QTimer(self)
        self._animation_timer.setInterval(_BREATHE_INTERVAL_MS)
        self._animation_timer.timeout.connect(self._animate_tick)

        self.setObjectName(AGENT_PET_OBJECT)
        self.setAttribute(QtCore.Qt.WA_StyledBackground, True)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setSizePolicy(QtWidgets.QSizePolicy.Fixed, QtWidgets.QSizePolicy.Fixed)
        self.setProperty("bandscopeAgentPetState", IDLE)
        self.setProperty("bandscopeAgentPetPulse", 1.0)
        self.setAccessibleName("Agent 状态指示灯")

        layout = QtWidgets.QHBoxLayout(self)
        layout.setContentsMargins(6, 2, 6, 2)
        layout.setSpacing(4)

        self._dot = _StatusDot(self)
        self._label = QtWidgets.QLabel(_LABELS[IDLE], self)
        self._label.setObjectName(f"{AGENT_PET_OBJECT}_label")
        self._label.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents, True)
        self._label.setAlignment(QtCore.Qt.AlignVCenter | QtCore.Qt.AlignLeft)
        layout.addWidget(self._dot, 0, QtCore.Qt.AlignVCenter)
        layout.addWidget(self._label, 0, QtCore.Qt.AlignVCenter)

        try:
            from bandscope.ui import theme

            theme.changed.connect(self._on_theme_changed)
        except Exception:
            pass

        self._apply_style()
        self._update_tooltip()

    # ------------------------------------------------------------------ 状态与外观
    def set_agent_state(self, state: str, text: Optional[str] = None) -> None:
        value = state if state in _STATES else IDLE
        self._state = value
        display = _strip_dot_prefix(text) if text is not None else _LABELS[value]
        self._label.setText(display or _LABELS[value])
        self.setProperty("bandscopeAgentPetState", value)
        self._apply_style()
        self._update_tooltip()
        if value in _ANIMATED:
            self.start_animation()
        else:
            self.stop_animation()

    def refresh(self, state: str, detail: str = "") -> None:
        base = label_for_state(state)
        text = f"{base} · {detail}"[:120] if detail else base
        self.set_agent_state(state, text)

    def state(self) -> str:
        return self._state

    def text(self) -> str:
        return self._label.text()

    def setText(self, text: str) -> None:  # noqa: N802 - 兼容旧 QLabel API
        self._label.setText(_strip_dot_prefix(text))
        self._update_tooltip()

    def lamp_color(self) -> str:
        palette = _PALETTES.get(_current_theme_name(), _PALETTES["dark"])
        return palette.get(self._state, palette[IDLE])

    def dot_alpha(self) -> float:
        return self._dot.alpha()

    def _on_theme_changed(self, _name: str = "") -> None:
        if sip.isdeleted(self):
            return
        self._apply_style()

    def _apply_style(self) -> None:
        color = self.lamp_color()
        hover_bg = _hover_bg_color()
        self.setStyleSheet(
            f"QWidget#{AGENT_PET_OBJECT} {{ background: transparent; border: none; border-radius: 4px; }}"
            f"QWidget#{AGENT_PET_OBJECT}:hover {{ background: {hover_bg}; }}"
        )
        self._label.setStyleSheet(
            f"color: {color}; font-size: 10px; background: transparent; border: none;"
        )
        self._dot.set_color(color)

    def _update_tooltip(self) -> None:
        tip = self._label.text() or label_for_state(self._state)
        waiting = self._waiting_sessions()
        if waiting:
            tip = f"{tip}（{waiting} 个会话等待确认）"
        self.setToolTip(f"{tip} — 点击打开 Agent")

    # ------------------------------------------------------------------ 呼吸动画
    def start_animation(self) -> None:
        if not self._animation_timer.isActive():
            self._phase = 0.0
            self._pulse = 1.0
            self._dot.set_alpha(1.0)
            self.setProperty("bandscopeAgentPetPulse", 1.0)
            self._animation_timer.start()

    def stop_animation(self) -> None:
        if self._animation_timer.isActive():
            self._animation_timer.stop()
        self._phase = 0.0
        self._pulse = 1.0
        self._dot.set_alpha(1.0)
        self.setProperty("bandscopeAgentPetPulse", 1.0)

    def is_animating(self) -> bool:
        return bool(self._animation_timer.isActive())

    def animation_phase(self) -> float:
        return float(self._phase)

    def _animate_tick(self) -> None:
        if sip.isdeleted(self):
            self._animation_timer.stop()
            return
        self._phase = (self._phase + _BREATHE_PHASE_STEP) % 1.0
        self._pulse = 0.5 * (1.0 + math.cos(2.0 * math.pi * self._phase))
        alpha = _BREATHE_MIN_ALPHA + (1.0 - _BREATHE_MIN_ALPHA) * self._pulse
        self._dot.set_alpha(alpha)
        self.setProperty("bandscopeAgentPetPulse", round(self._pulse, 4))

    # ------------------------------------------------------------------ 回调与交互
    def set_open_callback(self, callback: Callable[[], Any]) -> None:
        self._open_callback = callback

    def _open(self) -> None:
        if callable(self._open_callback):
            try:
                self._open_callback()
            except Exception:
                pass

    def _waiting_sessions(self) -> int:
        if callable(self._waiting_callback):
            try:
                return int(self._waiting_callback() or 0)
            except Exception:
                return 0
        return 0

    def mousePressEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.button() == QtCore.Qt.LeftButton:
            self._pressed = True
            event.accept()
            return
        if event.button() == QtCore.Qt.RightButton:
            self._menu().exec_(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.button() == QtCore.Qt.LeftButton and self._pressed:
            self._pressed = False
            if self.rect().contains(event.pos()):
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
        return menu

    def contextMenuEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._menu().exec_(event.globalPos())


__all__ = [
    "AgentPet",
    "IDLE",
    "WORKING",
    "WAITING",
    "UNREAD",
    "ERROR",
    "AGENT_PET_OBJECT",
    "label_for_state",
]
