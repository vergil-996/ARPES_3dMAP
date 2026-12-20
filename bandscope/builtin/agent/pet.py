# -*- coding: utf-8 -*-
"""Agent 悬浮浮标与窗口收缩/展开过渡动画。

设计语言（对齐 BandScope 中性黑白灰科研仪器风格）：
- 平面化极简胶囊（高度 34px、全圆角 17px），常态仅展示嵌入式状态指示灯与「Agent」，
  悬停时平滑微展开露出当前简短状态词，移开收回，不遮挡画布；
- 边缘立体纵深感：哑光扁平主体 + 1px 上亮下暗光影倒角边框 + 内顶微高光线 +
  双层克制投影，呈现轻薄悬浮铭牌质感；
- 嵌入式状态指示灯：空闲（鼠尾草绿常亮）、工作中（雾蓝 2.2s 正弦呼吸与微光晕）、
  等待确认/待恢复（暖琥珀常亮）、有新消息（柔薰衣草常亮）、需要检查（柔玫瑰常亮）；
- 默认停靠在画布区域右下角（避开右上角悬浮工具栏），支持自由拖拽按比例记忆、
  跟随主窗口移动缩放、双击复位、右键隐藏或展开；
- 最小化/展开时通过 ``WindowMorphOverlay`` 播放窗口快照到浮标的平滑缩放形变动画；
  离屏测试环境下自动降级，无原生浮窗残留、无异步动画阻塞。
"""
from __future__ import annotations

import math
import os
from typing import Any, Callable, Dict, Optional, Tuple

from PyQt5 import QtCore, QtGui, QtWidgets, sip

from bandscope.ui.floating_layer import (
    defer,
    is_layer_event,
    layer_blocked,
    raise_overlay,
)

IDLE = "idle"
WORKING = "working"
RECOVERING = "recovering"
WAITING = "waiting"
UNREAD = "unread"
ERROR = "error"

_STATES = {IDLE, WORKING, RECOVERING, WAITING, UNREAD, ERROR}
_ANIMATED = {WORKING, RECOVERING}
_LABELS: Dict[str, str] = {
    IDLE: "Agent 空闲",
    WORKING: "Agent 工作中",
    RECOVERING: "Agent 正在恢复",
    WAITING: "Agent 等待确认",
    UNREAD: "Agent 有新消息",
    ERROR: "Agent 需要检查",
}
_SHORT_LABELS: Dict[str, str] = {
    IDLE: "空闲",
    WORKING: "工作中",
    RECOVERING: "正在恢复",
    WAITING: "等待确认",
    UNREAD: "有新消息",
    ERROR: "需要检查",
}
_PALETTES: Dict[str, Dict[str, str]] = {
    "dark": {
        IDLE: "#7FB093",       # 柔和鼠尾草绿（常亮）
        WORKING: "#7DA8D6",    # 雾蓝（呼吸）
        RECOVERING: "#E09153", # 暖橙（呼吸，自主恢复中）
        WAITING: "#D1B779",    # 与 theme.WARNING 一致的暖琥珀
        UNREAD: "#A799CC",     # 柔薰衣草灰
        ERROR: "#E8A1A7",      # 与 theme.DANGER 一致的柔玫瑰
    },
    "light": {
        IDLE: "#3D7A57",       # 沉稳森林鼠尾草绿（常亮）
        WORKING: "#2F669E",    # 钢蓝（呼吸）
        RECOVERING: "#C4621D", # 赭橙（呼吸，自主恢复中）
        WAITING: "#9C702E",    # 与 theme.WARNING 一致的赭琥珀
        UNREAD: "#6B589B",     # 低饱和梅紫
        ERROR: "#B7555E",      # 与 theme.DANGER 一致的暗红
    },
}

_BREATHE_INTERVAL_MS = 50
_BREATHE_CYCLE_SEC = 2.2
_BREATHE_PHASE_STEP = (_BREATHE_INTERVAL_MS / 1000.0) / _BREATHE_CYCLE_SEC
_BREATHE_MIN_ALPHA = 0.30

_BUOY_POSITION_KEY = "agent/buoy_position_ratio"

AGENT_BUOY_OBJECT = "bandscope_agent_buoy"
# 保留旧常量名供兼容查询。
AGENT_PET_OBJECT = AGENT_BUOY_OBJECT


def _is_offscreen_platform() -> bool:
    env = str(os.environ.get("QT_QPA_PLATFORM", "") or "").strip().lower()
    if env in ("offscreen", "minimal", "minimalegl"):
        return True
    app = QtWidgets.QApplication.instance()
    if app is not None:
        try:
            name = str(app.platformName() or "").strip().lower()
            if name in ("offscreen", "minimal", "minimalegl"):
                return True
        except Exception:
            pass
    return False


def label_for_state(state: str) -> str:
    return _LABELS.get(state, _LABELS[IDLE])


def _strip_dot_prefix(text: str) -> str:
    value = str(text or "").strip()
    if value.startswith("●"):
        return value[1:].lstrip()
    return value


def _short_detail(state: str, full_text: str) -> str:
    cleaned = _strip_dot_prefix(full_text)
    if cleaned.startswith("Agent"):
        cleaned = cleaned[5:].lstrip(" ·:：-")
    return cleaned or _SHORT_LABELS.get(state, _SHORT_LABELS[IDLE])


def _current_theme_name() -> str:
    try:
        from bandscope.ui import theme

        name = str(theme.current_theme() or "dark").lower()
        return name if name in _PALETTES else "dark"
    except Exception:
        return "dark"


def _theme_color(token: str, fallback: str) -> QtGui.QColor:
    try:
        from bandscope.ui import theme

        pal = theme.PALETTES.get(theme.current_theme(), theme.PALETTES["dark"])
        return QtGui.QColor(pal.get(token, fallback))
    except Exception:
        return QtGui.QColor(fallback)


def _mix_color(first: QtGui.QColor, second: QtGui.QColor, ratio: float) -> QtGui.QColor:
    t = max(0.0, min(1.0, float(ratio)))
    r = round(first.red() + (second.red() - first.red()) * t)
    g = round(first.green() + (second.green() - first.green()) * t)
    b = round(first.blue() + (second.blue() - first.blue()) * t)
    a = round(first.alpha() + (second.alpha() - first.alpha()) * t)
    return QtGui.QColor(r, g, b, a)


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


def _paint_pill_surface(
    painter: QtGui.QPainter,
    pill_rect: QtCore.QRectF,
    radius: float,
    *,
    dark: bool,
    hover_progress: float = 0.0,
    pressed: bool = False,
    accent_tint: Optional[QtGui.QColor] = None,
    tint_strength: float = 0.0,
    opacity: float = 1.0,
) -> None:
    """绘制平面化极简 + 边缘立体纵深感的圆角胶囊表面。"""
    if pill_rect.isEmpty() or opacity <= 0.01:
        return
    painter.save()
    painter.setOpacity(max(0.0, min(1.0, opacity)))
    radius = max(0.0, min(float(radius), pill_rect.width() / 2.0, pill_rect.height() / 2.0))

    path = QtGui.QPainterPath()
    path.addRoundedRect(pill_rect, radius, radius)

    # 1) 双层克制投影（柔和弥散 + 贴地接触影）
    lift = 0.8 * hover_progress - (0.7 if pressed else 0.0)
    ambient_path = QtGui.QPainterPath()
    ambient_rect = pill_rect.adjusted(-1.0, 2.8 + lift, 1.0, 4.6 + lift)
    ambient_path.addRoundedRect(ambient_rect, radius + 1.0, radius + 1.0)
    ambient_alpha = (92 if dark else 18) + int(round(12 * hover_progress))
    if pressed:
        ambient_alpha = max(8, ambient_alpha - 26)
    painter.setPen(QtCore.Qt.NoPen)
    painter.setBrush(QtGui.QColor(0, 0, 0, ambient_alpha) if dark else QtGui.QColor(18, 22, 28, ambient_alpha))
    painter.drawPath(ambient_path)

    contact_path = QtGui.QPainterPath()
    contact_rect = pill_rect.adjusted(-0.2, 0.9 + lift * 0.4, 0.2, 1.8 + lift * 0.4)
    contact_path.addRoundedRect(contact_rect, radius + 0.2, radius + 0.2)
    contact_alpha = (128 if dark else 28) - (28 if pressed else 0)
    painter.setBrush(QtGui.QColor(0, 0, 0, contact_alpha) if dark else QtGui.QColor(18, 22, 28, contact_alpha))
    painter.drawPath(contact_path)

    # 2) 极简哑光扁平主体（微弱垂直亮度过渡，不显塑料光泽）
    if dark:
        base_top = _mix_color(QtGui.QColor("#202329"), QtGui.QColor("#282C34"), hover_progress * 0.75)
        base_bot = _mix_color(QtGui.QColor("#16181C"), QtGui.QColor("#1C1F25"), hover_progress * 0.75)
        if pressed:
            base_top, base_bot = base_bot, _mix_color(base_top, QtGui.QColor("#121417"), 0.3)
        base_top.setAlpha(244)
        base_bot.setAlpha(247)
    else:
        base_top = _mix_color(QtGui.QColor("#FFFFFF"), QtGui.QColor("#FFFFFF"), hover_progress)
        base_bot = _mix_color(QtGui.QColor("#F0F2F5"), QtGui.QColor("#F6F7F9"), hover_progress * 0.8)
        if pressed:
            base_top = QtGui.QColor("#EAEDF1")
            base_bot = QtGui.QColor("#F4F6F8")
        base_top.setAlpha(247)
        base_bot.setAlpha(249)

    body_grad = QtGui.QLinearGradient(pill_rect.topLeft(), pill_rect.bottomLeft())
    body_grad.setColorAt(0.0, base_top)
    body_grad.setColorAt(1.0, base_bot)
    painter.setBrush(QtGui.QBrush(body_grad))
    painter.setPen(QtCore.Qt.NoPen)
    painter.drawPath(path)

    # 3) 内缘纵深高光与微暗底沿（营造薄金属/磨砂玻璃铭牌的边缘厚度）
    painter.save()
    painter.setClipPath(path)
    inner_top_rect = pill_rect.adjusted(0.6, 0.85, -0.6, -0.6)
    inner_top_path = QtGui.QPainterPath()
    inner_top_path.addRoundedRect(inner_top_rect, max(0.0, radius - 0.6), max(0.0, radius - 0.6))
    hi_grad = QtGui.QLinearGradient(pill_rect.topLeft(), pill_rect.bottomLeft())
    if dark:
        hi_alpha = 20 if pressed else int(round(36 + 14 * hover_progress))
        hi_grad.setColorAt(0.0, QtGui.QColor(255, 255, 255, hi_alpha))
        hi_grad.setColorAt(0.45, QtGui.QColor(255, 255, 255, 0))
        hi_grad.setColorAt(1.0, QtGui.QColor(0, 0, 0, 38))
    else:
        hi_alpha = 130 if pressed else 220
        hi_grad.setColorAt(0.0, QtGui.QColor(255, 255, 255, hi_alpha))
        hi_grad.setColorAt(0.48, QtGui.QColor(255, 255, 255, 0))
        hi_grad.setColorAt(1.0, QtGui.QColor(20, 24, 32, 18))
    painter.setBrush(QtCore.Qt.NoBrush)
    painter.setPen(QtGui.QPen(QtGui.QBrush(hi_grad), 1.0))
    painter.drawPath(inner_top_path)
    painter.restore()

    # 4) 外缘 1px 光影倒角边框（顶部微亮 → 中部中性 → 底部微暗）
    border_rect = pill_rect.adjusted(0.5, 0.5, -0.5, -0.5)
    border_path = QtGui.QPainterPath()
    border_path.addRoundedRect(border_rect, max(0.0, radius - 0.5), max(0.0, radius - 0.5))
    if dark:
        rim_top = QtGui.QColor(255, 255, 255, int(round(56 + 22 * hover_progress)))
        rim_mid = QtGui.QColor("#31353D")
        rim_bot = QtGui.QColor(0, 0, 0, 170)
    else:
        rim_top = QtGui.QColor(255, 255, 255, 235)
        rim_mid = QtGui.QColor("#CED3DB")
        rim_bot = QtGui.QColor(27, 31, 37, int(round(68 + 18 * hover_progress)))

    if accent_tint is not None and tint_strength > 0.0:
        t = max(0.0, min(0.35, tint_strength))
        rim_mid = _mix_color(rim_mid, accent_tint, t)
        rim_top = _mix_color(rim_top, accent_tint, t * 0.5)

    edge_grad = QtGui.QLinearGradient(border_rect.topLeft(), border_rect.bottomLeft())
    edge_grad.setColorAt(0.0, rim_top)
    edge_grad.setColorAt(0.48, rim_mid)
    edge_grad.setColorAt(1.0, rim_bot)
    painter.setBrush(QtCore.Qt.NoBrush)
    painter.setPen(QtGui.QPen(QtGui.QBrush(edge_grad), 1.0))
    painter.drawPath(border_path)
    painter.restore()


class WindowMorphOverlay(QtWidgets.QWidget):
    """无边框透明形变过渡层：负责 Agent 窗口 ↔ 浮标的流畅收缩/展开动画。"""

    def __init__(
        self,
        owner_window: Optional[QtWidgets.QWidget],
        start_rect: QtCore.QRect,
        end_rect: QtCore.QRect,
        *,
        collapsing: bool,
        pixmap: Optional[QtGui.QPixmap] = None,
        lamp_color: Optional[str] = None,
        duration_ms: int = 230,
        on_finished: Optional[Callable[[], Any]] = None,
    ) -> None:
        flags = (
            QtCore.Qt.Tool
            | QtCore.Qt.FramelessWindowHint
            | QtCore.Qt.WindowTransparentForInput
            | QtCore.Qt.WindowDoesNotAcceptFocus
        )
        super().__init__(owner_window, flags)
        self.setObjectName("bandscope_agent_morph_overlay")
        self.setAttribute(QtCore.Qt.WA_TranslucentBackground, True)
        self.setAttribute(QtCore.Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(QtCore.Qt.WA_TransparentForMouseEvents, True)
        self.setFocusPolicy(QtCore.Qt.NoFocus)

        self._start_rect = QtCore.QRect(start_rect)
        self._end_rect = QtCore.QRect(end_rect)
        self._collapsing = bool(collapsing)
        self._pixmap = pixmap if (pixmap is not None and not pixmap.isNull()) else None
        self._lamp_color = QtGui.QColor(lamp_color) if lamp_color else None
        self._on_finished = on_finished
        self._progress = 0.0
        self._finished = False
        self._pad = 10

        self._anim = QtCore.QVariantAnimation(self)
        self._anim.setStartValue(0.0)
        self._anim.setEndValue(1.0)
        self._anim.setDuration(max(60, int(duration_ms)))
        self._anim.setEasingCurve(
            QtCore.QEasingCurve.OutCubic if collapsing else QtCore.QEasingCurve.OutCubic
        )
        self._anim.valueChanged.connect(self._on_step)
        self._anim.finished.connect(self._complete)

    def start(self) -> None:
        if _is_offscreen_platform() or not self._start_rect.isValid() or not self._end_rect.isValid():
            self._complete()
            return
        self._apply_progress(0.0)
        self.show()
        self.raise_()
        self._anim.start()

    def cancel(self) -> None:
        self._on_finished = None
        try:
            self._anim.stop()
        except Exception:
            pass
        self._finished = True
        try:
            self.hide()
            self.deleteLater()
        except RuntimeError:
            pass

    def _lerp_rect(self, t: float) -> QtCore.QRect:
        s, e = self._start_rect, self._end_rect
        x = round(s.x() + (e.x() - s.x()) * t)
        y = round(s.y() + (e.y() - s.y()) * t)
        w = max(24, round(s.width() + (e.width() - s.width()) * t))
        h = max(24, round(s.height() + (e.height() - s.height()) * t))
        return QtCore.QRect(x, y, w, h)

    def _on_step(self, value: Any) -> None:
        if self._finished or sip.isdeleted(self):
            return
        self._apply_progress(float(value))

    def _apply_progress(self, t: float) -> None:
        self._progress = max(0.0, min(1.0, float(t)))
        rect = self._lerp_rect(self._progress)
        pad = self._pad
        self.setGeometry(rect.adjusted(-pad, -pad, pad, pad))
        self.update()

    def _complete(self) -> None:
        if self._finished:
            return
        self._finished = True
        callback = self._on_finished
        self._on_finished = None
        try:
            self.hide()
        except RuntimeError:
            pass
        if callable(callback):
            try:
                callback()
            except Exception:
                pass
        try:
            self.deleteLater()
        except RuntimeError:
            pass

    def paintEvent(self, _event: Any) -> None:  # noqa: N802 - Qt API
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
            painter.setRenderHint(QtGui.QPainter.SmoothPixmapTransform, True)
            pad = float(self._pad)
            body = QtCore.QRectF(self.rect()).adjusted(pad, pad, -pad, -pad)
            if body.isEmpty():
                return
            dark = _current_theme_name() == "dark"
            t = self._progress
            if self._collapsing:
                radius = 10.0 + (17.0 - 10.0) * t
                snap_alpha = max(0.0, 1.0 - t * 1.45) * 0.92
                surface_alpha = min(1.0, 0.25 + t * 0.85)
                dot_alpha = max(0.0, (t - 0.45) / 0.55)
            else:
                radius = 17.0 + (10.0 - 17.0) * t
                snap_alpha = max(0.0, (t - 0.18) / 0.82) * 0.85
                surface_alpha = max(0.18, 1.0 - t * 0.55)
                dot_alpha = max(0.0, 1.0 - t * 2.2)

            _paint_pill_surface(
                painter,
                body,
                radius,
                dark=dark,
                hover_progress=0.15 if self._collapsing else 0.0,
                opacity=surface_alpha,
            )

            if self._pixmap is not None and snap_alpha > 0.01:
                painter.save()
                clip = QtGui.QPainterPath()
                clip.addRoundedRect(body.adjusted(0.8, 0.8, -0.8, -0.8), max(0.0, radius - 0.8), max(0.0, radius - 0.8))
                painter.setClipPath(clip)
                painter.setOpacity(snap_alpha)
                painter.drawPixmap(body.toRect(), self._pixmap)
                painter.restore()

            if self._lamp_color is not None and dot_alpha > 0.02 and body.height() <= 80.0:
                painter.save()
                painter.setOpacity(dot_alpha)
                cx = body.left() + 17.0
                cy = body.center().y()
                painter.setPen(QtCore.Qt.NoPen)
                painter.setBrush(self._lamp_color)
                painter.drawEllipse(QtCore.QPointF(cx, cy), 3.2, 3.2)
                painter.restore()
        finally:
            painter.end()


class AgentBuoy(QtWidgets.QWidget):
    """最小化后驻留在主窗口上的 Agent 极简胶囊浮标。

    - 常态紧凑胶囊（状态灯 + Agent），悬停平滑微展开显示详细状态；
    - 支持在主窗口内自由拖动并按比例记忆，双击复位默认位置（画布右下角）；
    - 左键单击展开 Agent 窗口，右键提供展开/待确认/复位/隐藏菜单。
    """

    PILL_HEIGHT = 34
    PILL_RADIUS = 17.0
    COMPACT_WIDTH = 86
    MAX_EXPANDED_WIDTH = 224
    SHADOW_PAD_X = 8
    SHADOW_PAD_TOP = 6
    SHADOW_PAD_BOTTOM = 10
    MARGIN_RIGHT = 16
    MARGIN_BOTTOM = 16
    DRAG_THRESHOLD = 5
    DOUBLE_CLICK_GUARD_MS = 200
    HOVER_ANIM_MS = 180
    RESET_ANIM_MS = 210

    def __init__(
        self,
        owner_window: Optional[QtWidgets.QWidget] = None,
        open_callback: Optional[Callable[[], Any]] = None,
        *,
        waiting_callback: Optional[Callable[..., Any]] = None,
        hide_callback: Optional[Callable[[], Any]] = None,
        settings: Any = None,
    ) -> None:
        self._native_floating = (owner_window is not None) and (not _is_offscreen_platform())
        flags = (
            (QtCore.Qt.Tool | QtCore.Qt.FramelessWindowHint)
            if self._native_floating
            else QtCore.Qt.Widget
        )
        super().__init__(owner_window, flags)
        if self._native_floating:
            self.setAttribute(QtCore.Qt.WA_TranslucentBackground, True)
            self.setAttribute(QtCore.Qt.WA_ShowWithoutActivating, True)

        self._owner_window = owner_window
        self._open_callback = open_callback
        self._waiting_callback = waiting_callback
        self._hide_callback = hide_callback
        self._settings = settings

        self._state = IDLE
        self._full_text = _LABELS[IDLE]
        self._detail_text = _SHORT_LABELS[IDLE]
        self._phase = 0.0
        self._pulse = 1.0
        self._dot_alpha = 1.0
        self._hover_progress = 0.0
        self._hovered = False
        self._pressed = False
        self._dragging = False
        self._drag_origin_global: Optional[QtCore.QPoint] = None
        self._drag_offset: Optional[QtCore.QPoint] = None
        self._user_ratio: Optional[Tuple[float, float]] = None
        self._last_local_pos: Optional[Tuple[int, int]] = None
        self._wanted = False
        self._disposed = False
        self._watched_region: Optional[QtWidgets.QWidget] = None

        self._animation_timer = QtCore.QTimer(self)
        self._animation_timer.setInterval(_BREATHE_INTERVAL_MS)
        self._animation_timer.timeout.connect(self._animate_tick)

        self._click_timer = QtCore.QTimer(self)
        self._click_timer.setSingleShot(True)
        self._click_timer.setInterval(self.DOUBLE_CLICK_GUARD_MS)
        self._click_timer.timeout.connect(self._open)

        self._hover_anim = QtCore.QPropertyAnimation(self, b"hoverProgress", self)
        self._hover_anim.setDuration(self.HOVER_ANIM_MS)
        self._hover_anim.setEasingCurve(QtCore.QEasingCurve.OutCubic)

        self._reset_anim = QtCore.QVariantAnimation(self)
        self._reset_anim.setDuration(self.RESET_ANIM_MS)
        self._reset_anim.setEasingCurve(QtCore.QEasingCurve.OutCubic)
        self._reset_anim.valueChanged.connect(self._on_reset_step)

        self.setObjectName(AGENT_BUOY_OBJECT)
        self.setCursor(QtCore.Qt.PointingHandCursor)
        self.setMouseTracking(True)
        self.setProperty("bandscopeAgentPetState", IDLE)
        self.setProperty("bandscopeAgentPetPulse", 1.0)
        self.setAccessibleName("Agent 悬浮浮标")

        self._load_saved_ratio()
        self._sync_size_for_progress()

        try:
            from bandscope.ui import theme

            theme.changed.connect(self._on_theme_changed)
        except Exception:
            pass

        self._install_event_filters()
        self._update_tooltip()
        self.hide()

    # ------------------------------------------------------------------ 生命周期与事件过滤
    def set_owner_window(self, owner_window: Optional[QtWidgets.QWidget]) -> None:
        if owner_window is self._owner_window:
            return
        self._remove_event_filters()
        self._owner_window = owner_window
        was_visible = self.isVisible()
        self._native_floating = (owner_window is not None) and (not _is_offscreen_platform())
        flags = (
            (QtCore.Qt.Tool | QtCore.Qt.FramelessWindowHint)
            if self._native_floating
            else QtCore.Qt.Widget
        )
        try:
            self.setParent(owner_window, flags)
            if self._native_floating:
                self.setAttribute(QtCore.Qt.WA_TranslucentBackground, True)
                self.setAttribute(QtCore.Qt.WA_ShowWithoutActivating, True)
        except RuntimeError:
            return
        self._install_event_filters()
        if was_visible or self._wanted:
            self.reposition()

    def _install_event_filters(self) -> None:
        owner = self._owner_window
        if owner is not None:
            try:
                owner.installEventFilter(self)
            except Exception:
                pass
            region = self._center_region()
            if region is not None:
                try:
                    region.installEventFilter(self)
                    self._watched_region = region
                except Exception:
                    self._watched_region = None
        app = QtWidgets.QApplication.instance()
        if app is not None:
            try:
                app.installEventFilter(self)
            except Exception:
                pass

    def _remove_event_filters(self) -> None:
        if self._watched_region is not None:
            try:
                if not sip.isdeleted(self._watched_region):
                    self._watched_region.removeEventFilter(self)
            except Exception:
                pass
            self._watched_region = None
        if self._owner_window is not None:
            try:
                if not sip.isdeleted(self._owner_window):
                    self._owner_window.removeEventFilter(self)
            except Exception:
                pass
        app = QtWidgets.QApplication.instance()
        if app is not None:
            try:
                app.removeEventFilter(self)
            except Exception:
                pass

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._wanted = False
        self._animation_timer.stop()
        self._click_timer.stop()
        self._hover_anim.stop()
        self._reset_anim.stop()
        self._remove_event_filters()
        try:
            from bandscope.ui import theme

            theme.changed.disconnect(self._on_theme_changed)
        except Exception:
            pass
        try:
            self.hide()
        except RuntimeError:
            pass

    # ------------------------------------------------------------------ 悬停动画属性
    def _get_hover_progress(self) -> float:
        return self._hover_progress

    def _set_hover_progress(self, value: float) -> None:
        clamped = max(0.0, min(1.0, float(value)))
        if abs(clamped - self._hover_progress) < 1e-4:
            return
        anchor_right = self._should_anchor_right()
        old_right_global = self.pos().x() + self.width()
        self._hover_progress = clamped
        self._sync_size_for_progress()
        if self._native_floating and self.isVisible() and anchor_right:
            new_x = old_right_global - self.width()
            self.move(new_x, self.pos().y())
        self.update()

    hoverProgress = QtCore.pyqtProperty(float, fget=_get_hover_progress, fset=_set_hover_progress)

    def _expanded_pill_width(self) -> int:
        font = self._detail_font()
        fm = QtGui.QFontMetrics(font)
        detail_w = fm.horizontalAdvance(self._detail_text)
        # compact + divider(12) + detail + right pad(6)
        width = self.COMPACT_WIDTH + 14 + detail_w + 6
        return max(self.COMPACT_WIDTH + 34, min(self.MAX_EXPANDED_WIDTH, width))

    def _current_pill_width(self) -> int:
        expanded = self._expanded_pill_width()
        return int(round(self.COMPACT_WIDTH + (expanded - self.COMPACT_WIDTH) * self._hover_progress))

    def _sync_size_for_progress(self) -> None:
        w = self._current_pill_width() + self.SHADOW_PAD_X * 2
        h = self.PILL_HEIGHT + self.SHADOW_PAD_TOP + self.SHADOW_PAD_BOTTOM
        if self.width() != w or self.height() != h:
            self.resize(w, h)

    def sizeHint(self) -> QtCore.QSize:  # noqa: N802 - Qt API
        return QtCore.QSize(
            self._current_pill_width() + self.SHADOW_PAD_X * 2,
            self.PILL_HEIGHT + self.SHADOW_PAD_TOP + self.SHADOW_PAD_BOTTOM,
        )

    def _should_anchor_right(self) -> bool:
        if self._user_ratio is None:
            return True
        return self._user_ratio[0] >= 0.5

    # ------------------------------------------------------------------ 状态与外观
    def set_agent_state(self, state: str, text: Optional[str] = None) -> None:
        value = state if state in _STATES else IDLE
        self._state = value
        display = _strip_dot_prefix(text) if text is not None else _LABELS[value]
        self._full_text = display or _LABELS[value]
        self._detail_text = _short_detail(value, self._full_text)
        self.setProperty("bandscopeAgentPetState", value)
        self._sync_size_for_progress()
        self._update_tooltip()
        if value in _ANIMATED:
            self.start_animation()
        else:
            self.stop_animation()
        self.update()

    def refresh(self, state: str, detail: str = "") -> None:
        base = label_for_state(state)
        text = f"{base} · {detail}"[:120] if detail else base
        self.set_agent_state(state, text)

    def state(self) -> str:
        return self._state

    def text(self) -> str:
        return self._full_text

    def detail_text(self) -> str:
        return self._detail_text

    def setText(self, text: str) -> None:  # noqa: N802 - 兼容旧 API
        cleaned = _strip_dot_prefix(text)
        self._full_text = cleaned or _LABELS[self._state]
        self._detail_text = _short_detail(self._state, self._full_text)
        self._sync_size_for_progress()
        self._update_tooltip()
        self.update()

    def lamp_color(self) -> str:
        palette = _PALETTES.get(_current_theme_name(), _PALETTES["dark"])
        return palette.get(self._state, palette[IDLE])

    def dot_alpha(self) -> float:
        return float(self._dot_alpha)

    def _on_theme_changed(self, _name: str = "") -> None:
        if sip.isdeleted(self):
            return
        self.update()

    def _update_tooltip(self) -> None:
        tip = self._full_text or label_for_state(self._state)
        waiting = self._waiting_sessions()
        if waiting:
            tip = f"{tip}（{waiting} 个会话等待确认）"
        hint = "单击展开；拖动定位；双击复位；右键隐藏" if self._user_ratio is not None else "单击展开；按住拖动；右键菜单"
        self.setToolTip(f"{tip}\n{hint}")

    # ------------------------------------------------------------------ 呼吸动画
    def start_animation(self) -> None:
        if not self._animation_timer.isActive():
            self._phase = 0.0
            self._pulse = 1.0
            self._dot_alpha = 1.0
            self.setProperty("bandscopeAgentPetPulse", 1.0)
            self._animation_timer.start()

    def stop_animation(self) -> None:
        if self._animation_timer.isActive():
            self._animation_timer.stop()
        self._phase = 0.0
        self._pulse = 1.0
        self._dot_alpha = 1.0
        self.setProperty("bandscopeAgentPetPulse", 1.0)
        self.update()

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
        self._dot_alpha = _BREATHE_MIN_ALPHA + (1.0 - _BREATHE_MIN_ALPHA) * self._pulse
        self.setProperty("bandscopeAgentPetPulse", round(self._pulse, 4))
        self.update()

    # ------------------------------------------------------------------ 显隐与定位
    def show_buoy(self) -> None:
        self._wanted = True
        self._hovered = False
        self._hover_anim.stop()
        self._hover_progress = 0.0
        self._sync_size_for_progress()
        self.reposition()

    def hide_buoy(self) -> None:
        self._wanted = False
        self._click_timer.stop()
        self._hover_anim.stop()
        self._reset_anim.stop()
        self._hovered = False
        self._hover_progress = 0.0
        self._sync_size_for_progress()
        try:
            self.hide()
        except RuntimeError:
            pass

    @property
    def wanted(self) -> bool:
        return self._wanted

    @property
    def user_ratio(self) -> Optional[Tuple[float, float]]:
        return self._user_ratio

    @property
    def last_local_position(self) -> Optional[Tuple[int, int]]:
        return self._last_local_pos

    def _load_saved_ratio(self) -> None:
        raw = _setting_get(self._settings, _BUOY_POSITION_KEY, None)
        if isinstance(raw, (list, tuple)) and len(raw) == 2:
            try:
                self._user_ratio = (
                    max(0.0, min(1.0, float(raw[0]))),
                    max(0.0, min(1.0, float(raw[1]))),
                )
            except Exception:
                self._user_ratio = None

    def _save_ratio(self) -> None:
        if self._settings is None:
            return
        if self._user_ratio is None:
            _setting_set(self._settings, _BUOY_POSITION_KEY, None)
        else:
            _setting_set(
                self._settings,
                _BUOY_POSITION_KEY,
                [round(self._user_ratio[0], 4), round(self._user_ratio[1], 4)],
            )

    def set_user_ratio(self, ratio: Optional[Tuple[float, float]]) -> None:
        if ratio is None:
            self._user_ratio = None
        else:
            self._user_ratio = (
                max(0.0, min(1.0, float(ratio[0]))),
                max(0.0, min(1.0, float(ratio[1]))),
            )
        self._save_ratio()
        self._update_tooltip()
        self.reposition()

    def clear_user_position(self, *, animate: bool = False) -> None:
        old_pos = self.pos()
        self._user_ratio = None
        self._save_ratio()
        self._update_tooltip()
        if animate and self._native_floating and self.isVisible():
            target_pos = self._compute_target_global_pos()
            if target_pos is not None and target_pos != old_pos:
                self._reset_anim.stop()
                self._reset_anim.setStartValue(old_pos)
                self._reset_anim.setEndValue(target_pos)
                self._reset_anim.start()
                return
        self.reposition()

    def _on_reset_step(self, value: Any) -> None:
        if sip.isdeleted(self) or not isinstance(value, QtCore.QPoint):
            return
        self.move(value)

    def _center_region(self) -> Optional[QtWidgets.QWidget]:
        owner = self._owner_window
        if owner is None:
            return None
        try:
            if sip.isdeleted(owner):
                return None
            region = owner.findChild(QtWidgets.QWidget, "ShellCenterRegion")
            if region is not None and not sip.isdeleted(region) and region.isVisible() and region.width() >= 120 and region.height() >= 80:
                return region
        except RuntimeError:
            pass
        return None

    def _drag_bounds_local(self) -> QtCore.QRect:
        """允许拖动的宿主客户区边界（避开顶栏 60px 与底栏 28px）。"""
        owner = self._owner_window
        if owner is None:
            return QtCore.QRect(0, 0, 800, 600)
        w = max(200, int(owner.width()))
        h = max(160, int(owner.height()))
        top_margin = 64 if h > 220 else 8
        bottom_margin = 34 if h > 220 else 8
        return QtCore.QRect(8, top_margin, max(120, w - 16), max(80, h - top_margin - bottom_margin))

    def _default_local_pos(self, pill_w: int, pill_h: int) -> Tuple[int, int]:
        owner = self._owner_window
        bounds = self._drag_bounds_local()
        region = self._center_region()
        if owner is not None and region is not None:
            try:
                top_left = owner.mapFromGlobal(region.mapToGlobal(QtCore.QPoint(0, 0)))
                rx = top_left.x() + region.width() - pill_w - self.MARGIN_RIGHT
                ry = top_left.y() + region.height() - pill_h - self.MARGIN_BOTTOM
                return (
                    max(bounds.left(), min(bounds.right() - pill_w + 1, rx)),
                    max(bounds.top(), min(bounds.bottom() - pill_h + 1, ry)),
                )
            except RuntimeError:
                pass
        rx = bounds.right() - pill_w - self.MARGIN_RIGHT + 1
        ry = bounds.bottom() - pill_h - self.MARGIN_BOTTOM + 1
        return (
            max(bounds.left(), rx),
            max(bounds.top(), ry),
        )

    def _compute_local_pill_pos(self, pill_w: int, pill_h: int) -> Tuple[int, int]:
        bounds = self._drag_bounds_local()
        if self._user_ratio is None:
            return self._default_local_pos(pill_w, pill_h)
        span_x = max(0, bounds.width() - pill_w)
        span_y = max(0, bounds.height() - pill_h)
        lx = bounds.left() + int(round(self._user_ratio[0] * span_x))
        ly = bounds.top() + int(round(self._user_ratio[1] * span_y))
        return (
            max(bounds.left(), min(bounds.right() - pill_w + 1, lx)),
            max(bounds.top(), min(bounds.bottom() - pill_h + 1, ly)),
        )

    def _compute_target_global_pos(self) -> Optional[QtCore.QPoint]:
        owner = self._owner_window
        if owner is None:
            return None
        pill_w = self._current_pill_width()
        pill_h = self.PILL_HEIGHT
        lx, ly = self._compute_local_pill_pos(pill_w, pill_h)
        self._last_local_pos = (lx, ly)
        try:
            return owner.mapToGlobal(QtCore.QPoint(lx - self.SHADOW_PAD_X, ly - self.SHADOW_PAD_TOP))
        except RuntimeError:
            return None

    def target_pill_rect_global(self) -> QtCore.QRect:
        """返回浮标紧凑胶囊在屏幕上的目标矩形（供收缩动画瞄准终点）。"""
        owner = self._owner_window
        pill_w = self.COMPACT_WIDTH
        pill_h = self.PILL_HEIGHT
        if owner is None:
            return QtCore.QRect(0, 0, pill_w, pill_h)
        lx, ly = self._compute_local_pill_pos(pill_w, pill_h)
        try:
            origin = owner.mapToGlobal(QtCore.QPoint(lx, ly))
            return QtCore.QRect(origin.x(), origin.y(), pill_w, pill_h)
        except RuntimeError:
            return QtCore.QRect(0, 0, pill_w, pill_h)

    def pill_rect_global(self) -> QtCore.QRect:
        """当前浮标胶囊的全局矩形（供展开动画起点）。"""
        if self._native_floating and self.isVisible():
            return QtCore.QRect(
                self.pos().x() + self.SHADOW_PAD_X,
                self.pos().y() + self.SHADOW_PAD_TOP,
                self._current_pill_width(),
                self.PILL_HEIGHT,
            )
        return self.target_pill_rect_global()

    def _owner_ready(self) -> bool:
        owner = self._owner_window
        if owner is None:
            return False
        try:
            if sip.isdeleted(owner):
                return False
            if not owner.isVisible() or owner.isMinimized():
                return False
            return True
        except RuntimeError:
            return False

    def reposition(self) -> None:
        if self._disposed:
            return
        owner = self._owner_window
        blocked = False
        try:
            blocked = bool(owner is not None and layer_blocked(owner))
        except Exception:
            blocked = False

        if not self._wanted or blocked or not self._owner_ready():
            if self._native_floating:
                try:
                    self.hide()
                except RuntimeError:
                    pass
            elif not self._wanted:
                try:
                    self.hide()
                except RuntimeError:
                    pass
            return

        if self._watched_region is None or sip.isdeleted(self._watched_region):
            region = self._center_region()
            if region is not None:
                try:
                    region.installEventFilter(self)
                    self._watched_region = region
                except Exception:
                    self._watched_region = None

        self._sync_size_for_progress()
        pos = self._compute_target_global_pos()
        if not self._native_floating:
            # 离屏环境不弹顶层窗口，但位置计算保持有效供测试核对。
            return
        if pos is not None and self.pos() != pos:
            self.move(pos)
        if not self.isVisible():
            self.show()
            raise_overlay(self, owner)

    # ------------------------------------------------------------------ 绘制
    @staticmethod
    def _brand_font() -> QtGui.QFont:
        font = QtWidgets.QApplication.font()
        font.setPixelSize(12)
        font.setWeight(QtGui.QFont.DemiBold)
        return font

    @staticmethod
    def _detail_font() -> QtGui.QFont:
        font = QtWidgets.QApplication.font()
        font.setPixelSize(11)
        font.setWeight(QtGui.QFont.Normal)
        return font

    def _pill_local_rect(self) -> QtCore.QRectF:
        return QtCore.QRectF(
            float(self.SHADOW_PAD_X),
            float(self.SHADOW_PAD_TOP),
            float(self.width() - self.SHADOW_PAD_X * 2),
            float(self.PILL_HEIGHT),
        )

    def paintEvent(self, _event: Any) -> None:  # noqa: N802 - Qt API
        painter = QtGui.QPainter(self)
        try:
            painter.setRenderHint(QtGui.QPainter.Antialiasing, True)
            painter.setRenderHint(QtGui.QPainter.TextAntialiasing, True)
            pill = self._pill_local_rect()
            if pill.isEmpty():
                return

            dark = _current_theme_name() == "dark"
            lamp = QtGui.QColor(self.lamp_color())
            urgent_tint = 0.20 if self._state in (WAITING, ERROR) else (0.10 if self._state == WORKING else 0.0)
            _paint_pill_surface(
                painter,
                pill,
                self.PILL_RADIUS,
                dark=dark,
                hover_progress=self._hover_progress,
                pressed=self._pressed,
                accent_tint=lamp,
                tint_strength=urgent_tint * (0.65 + 0.35 * self._hover_progress),
            )

            # 嵌入式指示灯（微凹槽 + 柔和光晕 + 抗锯齿核心灯珠 + 针尖高光）
            cx = pill.left() + 17.5
            cy = pill.center().y()
            dot_center = QtCore.QPointF(cx, cy)

            # 微凹槽座圈
            painter.setPen(QtCore.Qt.NoPen)
            socket_bg = QtGui.QColor(0, 0, 0, 62) if dark else QtGui.QColor(24, 28, 36, 20)
            painter.setBrush(socket_bg)
            painter.drawEllipse(dot_center, 4.7, 4.7)

            # 柔和弥散光晕
            halo_radius = 7.2 + (2.0 * self._pulse if self._state == WORKING else 0.0)
            halo_alpha = (
                (0.16 + 0.24 * self._pulse) if self._state == WORKING
                else (0.34 if self._state in (WAITING, ERROR) else 0.22)
            )
            halo_grad = QtGui.QRadialGradient(dot_center, halo_radius)
            halo_inner = QtGui.QColor(lamp)
            halo_inner.setAlphaF(min(1.0, halo_alpha))
            halo_outer = QtGui.QColor(lamp)
            halo_outer.setAlphaF(0.0)
            halo_grad.setColorAt(0.0, halo_inner)
            halo_grad.setColorAt(1.0, halo_outer)
            painter.setBrush(QtGui.QBrush(halo_grad))
            painter.drawEllipse(dot_center, halo_radius, halo_radius)

            # 核心灯珠
            core = QtGui.QColor(lamp)
            core.setAlphaF(self._dot_alpha)
            painter.setBrush(core)
            painter.drawEllipse(dot_center, 3.25, 3.25)

            # 微小高光点，让灯珠更有实体微质感
            spec = QtGui.QColor(255, 255, 255, int(round(135 * self._dot_alpha)))
            painter.setBrush(spec)
            painter.drawEllipse(QtCore.QPointF(cx - 1.0, cy - 1.0), 0.9, 0.9)

            # 裁切到胶囊内部绘制文字（悬停展开过程丝滑不溢出）
            painter.save()
            clip = QtGui.QPainterPath()
            clip.addRoundedRect(pill.adjusted(2.0, 1.0, -2.0, -1.0), self.PILL_RADIUS - 1.0, self.PILL_RADIUS - 1.0)
            painter.setClipPath(clip)

            text_1 = _theme_color("TEXT_1", "#ECEEF1" if dark else "#282B30")
            text_2 = _theme_color("TEXT_2", "#A1A5AD" if dark else "#656B74")
            text_3 = _theme_color("TEXT_3", "#737881" if dark else "#8C929B")

            brand_font = self._brand_font()
            painter.setFont(brand_font)
            painter.setPen(text_1)
            brand_left = pill.left() + 28.0
            brand_fm = QtGui.QFontMetrics(brand_font)
            brand_w = brand_fm.horizontalAdvance("Agent")
            brand_rect = QtCore.QRectF(brand_left, pill.top(), brand_w + 4.0, pill.height())
            painter.drawText(brand_rect, QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, "Agent")

            if self._hover_progress > 0.04:
                painter.setOpacity(max(0.0, min(1.0, (self._hover_progress - 0.04) / 0.96)))
                div_x = brand_left + brand_w + 7.5
                div_color = QtGui.QColor(text_3)
                div_color.setAlpha(120)
                painter.setPen(QtGui.QPen(div_color, 1.0))
                painter.drawLine(
                    QtCore.QPointF(div_x, pill.center().y() - 5.0),
                    QtCore.QPointF(div_x, pill.center().y() + 5.0),
                )
                detail_font = self._detail_font()
                painter.setFont(detail_font)
                detail_color = lamp if self._state in (WAITING, ERROR) else text_2
                painter.setPen(detail_color)
                detail_rect = QtCore.QRectF(
                    div_x + 7.5,
                    pill.top(),
                    max(0.0, pill.right() - (div_x + 7.5) - 10.0),
                    pill.height(),
                )
                painter.drawText(detail_rect, QtCore.Qt.AlignLeft | QtCore.Qt.AlignVCenter, self._detail_text)
            painter.restore()
        finally:
            painter.end()

    # ------------------------------------------------------------------ 交互：悬停、点击、拖动、双击、右键
    def enterEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._hovered = True
        if not self._dragging:
            self._animate_hover(1.0)
        super().enterEvent(event)

    def leaveEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._hovered = False
        if not self._dragging:
            self._animate_hover(0.0)
        super().leaveEvent(event)

    def _animate_hover(self, target: float) -> None:
        if _is_offscreen_platform():
            self._set_hover_progress(target)
            return
        self._hover_anim.stop()
        self._hover_anim.setStartValue(self._hover_progress)
        self._hover_anim.setEndValue(float(target))
        self._hover_anim.start()

    def set_open_callback(self, callback: Callable[[], Any]) -> None:
        self._open_callback = callback

    def set_hide_callback(self, callback: Optional[Callable[[], Any]]) -> None:
        self._hide_callback = callback

    def _open(self) -> None:
        if callable(self._open_callback):
            try:
                self._open_callback()
            except Exception:
                pass

    def _request_hide(self) -> None:
        if callable(self._hide_callback):
            try:
                self._hide_callback()
                return
            except Exception:
                pass
        self.hide_buoy()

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
            self._dragging = False
            self._drag_origin_global = event.globalPos()
            self._drag_offset = event.globalPos() - self.pos()
            self.update()
            event.accept()
            return
        if event.button() == QtCore.Qt.RightButton:
            self._menu().exec_(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if self._pressed and self._drag_origin_global is not None and self._drag_offset is not None:
            if not self._dragging:
                if (event.globalPos() - self._drag_origin_global).manhattanLength() >= self.DRAG_THRESHOLD:
                    self._dragging = True
                    self._click_timer.stop()
                    self.setCursor(QtCore.Qt.ClosedHandCursor)
            if self._dragging:
                self._drag_to(event.globalPos())
                event.accept()
                return
        super().mouseMoveEvent(event)

    def _drag_to(self, global_pos: QtCore.QPoint) -> None:
        owner = self._owner_window
        if owner is None or self._drag_offset is None:
            return
        try:
            top_left = global_pos - self._drag_offset
            pill_global = QtCore.QPoint(top_left.x() + self.SHADOW_PAD_X, top_left.y() + self.SHADOW_PAD_TOP)
            local = owner.mapFromGlobal(pill_global)
            bounds = self._drag_bounds_local()
            pill_w = self._current_pill_width()
            pill_h = self.PILL_HEIGHT
            clamped_x = max(bounds.left(), min(bounds.right() - pill_w + 1, int(local.x())))
            clamped_y = max(bounds.top(), min(bounds.bottom() - pill_h + 1, int(local.y())))
            self._last_local_pos = (clamped_x, clamped_y)
            if self._native_floating:
                self.move(
                    owner.mapToGlobal(
                        QtCore.QPoint(clamped_x - self.SHADOW_PAD_X, clamped_y - self.SHADOW_PAD_TOP)
                    )
                )
            span_x = max(1, bounds.width() - pill_w)
            span_y = max(1, bounds.height() - pill_h)
            self._user_ratio = (
                max(0.0, min(1.0, (clamped_x - bounds.left()) / span_x)),
                max(0.0, min(1.0, (clamped_y - bounds.top()) / span_y)),
            )
        except RuntimeError:
            pass

    def mouseReleaseEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.button() == QtCore.Qt.LeftButton and self._pressed:
            was_dragging = self._dragging
            self._pressed = False
            self._dragging = False
            self._drag_origin_global = None
            self._drag_offset = None
            self.setCursor(QtCore.Qt.PointingHandCursor)
            self.update()
            if was_dragging:
                self._save_ratio()
                self._update_tooltip()
                if not self._hovered:
                    self._animate_hover(0.0)
            elif self.rect().contains(event.pos()):
                if self._user_ratio is None:
                    self._open()
                else:
                    self._click_timer.start()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        if event.button() == QtCore.Qt.LeftButton:
            self._click_timer.stop()
            self._pressed = False
            self._dragging = False
            if self._user_ratio is not None:
                self.clear_user_position(animate=True)
            else:
                self._open()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def _menu(self) -> QtWidgets.QMenu:
        menu = QtWidgets.QMenu(self)
        open_action = menu.addAction("展开 Agent 窗口")
        open_action.triggered.connect(lambda _checked=False: self._open())
        waiting = self._waiting_sessions()
        if waiting:
            waiting_action = menu.addAction(f"查看等待确认的会话（{waiting}）")
            waiting_action.triggered.connect(lambda _checked=False: self._open())
        menu.addSeparator()
        reset_action = menu.addAction("复位默认位置")
        reset_action.setEnabled(self._user_ratio is not None)
        reset_action.triggered.connect(lambda _checked=False: self.clear_user_position(animate=True))
        hide_action = menu.addAction("隐藏浮标")
        hide_action.triggered.connect(lambda _checked=False: self._request_hide())
        return menu

    def contextMenuEvent(self, event: Any) -> None:  # noqa: N802 - Qt API
        self._menu().exec_(event.globalPos())

    # ------------------------------------------------------------------ 宿主跟随
    def eventFilter(self, watched: QtCore.QObject, event: QtCore.QEvent) -> bool:  # noqa: N802 - Qt API
        try:
            if self._disposed:
                return False
            etype = event.type()
            if watched is self._owner_window:
                if etype in (
                    QtCore.QEvent.Move,
                    QtCore.QEvent.Resize,
                    QtCore.QEvent.Show,
                    QtCore.QEvent.WindowStateChange,
                ):
                    defer(self, 0, self.reposition)
                elif etype in (QtCore.QEvent.Hide, QtCore.QEvent.Close):
                    if self._native_floating:
                        self.hide()
            elif watched is self._watched_region:
                if etype in (QtCore.QEvent.Move, QtCore.QEvent.Resize, QtCore.QEvent.Show):
                    defer(self, 0, self.reposition)
            elif is_layer_event(watched, event):
                defer(self, 0, self.reposition)
        except RuntimeError:
            return False
        return False


# 兼容别名：既有导入 AgentPet 的调用点可直接复用浮标组件。
AgentPet = AgentBuoy

__all__ = [
    "AgentBuoy",
    "AgentPet",
    "WindowMorphOverlay",
    "IDLE",
    "WORKING",
    "WAITING",
    "UNREAD",
    "ERROR",
    "AGENT_BUOY_OBJECT",
    "AGENT_PET_OBJECT",
    "label_for_state",
]
