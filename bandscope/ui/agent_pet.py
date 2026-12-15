# -*- coding: utf-8 -*-
"""Agent 浮标：窗口收起后的常驻状态灯珠，以及顶部栏上的同款状态标记。

浮标是一枚悬在画布上方的灯珠：球体里嵌一枚状态指示灯，腰部一圈倾斜的环是
上下文占用，下方有投影。光源统一在左上；鼠标移上去上浮，按下时下沉。
状态只靠灯的亮灭、颜色与呼吸区分：灭 = 空闲，白灯呼吸 = 工作中，琥珀灯呼吸
并整体放大 = 待确认，白灯常亮 = 未读。颜色只有中性灰和「待确认」一种琥珀。
"""
from __future__ import annotations

import math
import time

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen, QPolygon, QRadialGradient, QRegion
from PyQt5.QtWidgets import QApplication, QMenu, QWidget

from bandscope.ui import theme
from bandscope.ui.agent_common import card_waits_for_user, task_state_kind
from bandscope.ui.floating_layer import layer_blocked

IDLE = "idle"
WORKING = "working"
WAITING = "waiting"
UNREAD = "unread"

#: 外部 MCP 客户端没有「运行中」概念：一次工具调用刚结束的一小段时间内仍按工作中显示。
MCP_FLASH_SECONDS = 1.5
#: 浮标在位期间的低频自检：别的顶层窗口、模态框和应用激活状态都可能随时变化。
_POLL_MS = 200
_TICK_MS = 33
#: 呼吸周期：工作中慢，待确认快。
_BREATH_SECONDS = {WORKING: 1.2, WAITING: 0.8}
_POSITION_KEY = "agent/pet_pos"
_MARGIN = 24
#: 亮灯的颜色。theme 的中性令牌随主题反色（浅色主题下 TEXT_1 是深色），不能表示「亮」。
LAMP_ON = "#FFFFFF"


def _dialog_waiting_sessions(dialog):
    getter = getattr(dialog, "waiting_sessions", None)
    if not callable(getter):
        return []
    try:
        items = getter()
    except Exception:
        return []
    return list(items) if isinstance(items, (list, tuple)) else []


def _dialog_running_sessions(dialog):
    getter = getattr(dialog, "running_sessions", None)
    if not callable(getter):
        return []
    try:
        items = getter()
    except Exception:
        return []
    return list(items) if isinstance(items, (list, tuple)) else []


def _dialog_unread_sessions(dialog):
    getter = getattr(dialog, "unread_sessions", None)
    if not callable(getter):
        return []
    try:
        items = getter()
    except Exception:
        return []
    return list(items) if isinstance(items, (list, tuple)) else []


def _intrinsic_activity_state(dialog):
    """当前显示会话与窗口级确认/未读本身的状态，尚未汇总其他会话。"""
    if getattr(dialog, "_confirming", False):
        name = getattr(dialog, "_awaiting_name", "")
        return WAITING, f"正在等你确认：{name}" if name else "正在等你确认"
    snapshot = getattr(dialog, "_snapshot", None)
    if not isinstance(snapshot, dict):
        snapshot = {}
    kind = task_state_kind(snapshot.get("state"))
    cards = getattr(dialog, "_cards", None) or {}
    latest_plan = None
    getter = getattr(dialog, "_latest_plan_id", None)
    if callable(getter):
        try:
            latest_plan = getter()
        except Exception:
            latest_plan = None
    for card_id, card in cards.items():
        if not isinstance(card, dict) or not card_waits_for_user(card):
            continue
        if card.get("kind") == "plan" and latest_plan is not None and card_id != latest_plan:
            continue
        card_kind = card.get("kind")
        if card_kind == "question":
            return WAITING, "正在等你回答"
        if card_kind == "plan":
            return WAITING, "正在等你确认计划"
        if card_kind == "choice":
            return WAITING, "正在等你选择"
        if card_kind == "skill_preview":
            return WAITING, "正在等你确认 Skill"
        if card_kind == "permission":
            return WAITING, "正在等你确认"
    if kind == "waiting_answer":
        return WAITING, "正在等你回答"
    if kind == "waiting_plan":
        return WAITING, "正在等你确认计划"
    if kind == "waiting_approval":
        return WAITING, "正在等你确认"
    if kind == "waiting_background":
        return WORKING, "正在后台计算…"
    if kind == "preparing":
        return WORKING, "正在准备任务"
    if kind == "paused":
        return IDLE, "已暂停"
    if snapshot.get("running"):
        return WORKING, "正在思考…"
    if kind == "running":
        return WORKING, "正在思考…"
    if time.monotonic() - getattr(dialog, "_mcp_seen", 0.0) < MCP_FLASH_SECONDS:
        return WORKING, "外部 MCP 客户端正在操作"
    if getattr(dialog, "_unread", False):
        return UNREAD, getattr(dialog, "_unread_text", "") or "有未读的回复"
    return IDLE, "空闲"


def activity_state(dialog):
    """窗口此刻对外呈现的状态与一行说明；只读，不改任何状态。

    后台会话有询问时，浮球汇总「有几个会话在等你确认」，而当前会话的具体等待
    文案保持不变。"""
    state, detail = _intrinsic_activity_state(dialog)
    waiting = _dialog_waiting_sessions(dialog)
    if waiting:
        count = len(waiting)
        if state == WAITING and count == 1:
            return WAITING, detail
        return WAITING, f"有 {count} 个会话在等你确认"
    unread = _dialog_unread_sessions(dialog)
    if unread and state == IDLE:
        return UNREAD, f"有 {len(unread)} 个会话已完成，点开查看"
    running = _dialog_running_sessions(dialog)
    if running and state == IDLE:
        return WORKING, f"有 {len(running)} 个会话正在运行"
    return state, detail


def _mix(start, end, share):
    """两个不透明颜色按 share 线性插值（0 = start，1 = end）。"""
    share = min(1.0, max(0.0, share))
    first, second = start.getRgb()[:3], end.getRgb()[:3]
    return QColor(*(round(a + (b - a) * share) for a, b in zip(first, second)))


class _StateGlyph(QWidget):
    """状态灯的公共部分：呼吸相位与定时器。"""

    def __init__(self, parent=None, flags=Qt.Widget):
        super().__init__(parent, flags)
        self._state = IDLE
        self._phase = 0.0
        self._timer = QTimer(self, interval=_TICK_MS)
        self._timer.timeout.connect(self._tick)
        theme.changed.connect(self._theme_changed)

    def _theme_changed(self, _name):
        try:
            self.update()
        except RuntimeError:
            # 主题切换遍历监听器时控件的 C++ 对象可能已经销毁。
            pass

    def _set_state(self, state):
        if state == self._state:
            return
        self._state = state
        self._animate()

    def _animate(self):
        """有动效要跑时启动定时器；是否停表由 _advance 决定。"""
        if self._state in _BREATH_SECONDS or self._pending_motion():
            self._timer.start()
        else:
            self._timer.stop()
        self.update()

    def _pending_motion(self):
        """子类是否还有别的动画没走完。"""
        return False

    def _tick(self):
        period = _BREATH_SECONDS.get(self._state)
        if period is not None:
            self._phase = (self._phase + 2 * math.pi * _TICK_MS / (period * 1000.0)) % (2 * math.pi)
        if self._advance():
            self.update()
        else:
            self._timer.stop()

    def _advance(self):
        """走一步动画；返回 False 表示已经没有东西在动。"""
        return self._state in _BREATH_SECONDS

    @property
    def _level(self):
        """灯的亮度 0..1：工作中与待确认呼吸，未读常亮，空闲熄灭。"""
        if self._state in _BREATH_SECONDS:
            return 0.72 + 0.28 * math.cos(self._phase)
        return 1.0 if self._state == UNREAD else 0.0


class AgentPet(_StateGlyph):
    """Agent 窗口收起后的常驻灯珠：单击打开窗口，拖动移动，右键出菜单。

    只在应用处于激活状态、主窗口可见且没有别的顶层窗口压在上面时显示；
    位置记在 `agent/pet_pos`，每次显示都夹回所在屏幕的可用区。
    """

    #: 窗口比球体大出来的部分是光晕、环与投影的留白：透明，且不接收点击。
    WIDTH = 68
    HEIGHT = 76
    CENTER_X = 34
    CENTER_Y = 34
    RADIUS = 20
    LENS = 8
    BEZEL = 2
    HALO = 6
    #: 倾斜环：椭圆中心在球心下方 RING_DROP，半轴 RING_A / RING_B；右端抬高。
    RING_A = 27
    RING_B = 9
    RING_DROP = 4
    RING_TILT = -18.0
    RING_TILT_HOVER = -12.0
    #: 待确认时整组图形（球、环、投影）绕球心放大到这个倍数。
    WAIT_SCALE = 1.1
    #: 投影三组参数：中心相对球心的偏移 x / y、半径 x / y、alpha。
    _SHADOW_REST = (2.0, 26.0, 17.0, 4.5, 110)
    _SHADOW_HOVER = (2.0, 29.0, 20.0, 5.0, 80)
    _SHADOW_PRESS = (2.0, 25.0, 16.0, 4.0, 135)
    _ELEV_STEP = 0.14
    _SCALE_STEP = 0.02

    open_requested = pyqtSignal()
    hide_requested = pyqtSignal()

    def __init__(self, host, dialog, parent=None):
        super().__init__(parent if parent is not None else host, Qt.Tool | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setFixedSize(self.WIDTH, self.HEIGHT)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName("Agent 浮标")
        self.host = host
        self.dialog = dialog
        self._settings = getattr(host, "settings", None)
        self._wanted = False
        self._share = 0.0
        self._press = None
        self._offset = QPoint()
        self._moved = False
        self._hover = False
        self._elev = 0.0
        self._elev_target = 0.0
        self._scale = 1.0
        self._poll = QTimer(self, interval=_POLL_MS)
        self._poll.timeout.connect(self._sync_visibility)
        app = QApplication.instance()
        if app is not None:
            app.applicationStateChanged.connect(self._sync_visibility)
        if host is not None:
            host.installEventFilter(self)
        self._update_mask()
        self.hide()

    # ------------------------------------------------------------------- state

    def refresh(self, state, detail):
        """对话框发来新状态：换灯、提示文字与上下文环。"""
        self._set_state(state)
        self.setToolTip(f"Agent {detail}")
        self._share = self._context_share()
        self.update()

    def _context_share(self):
        getter = getattr(self.dialog, "context_usage", None)
        if callable(getter):
            try:
                used, window = getter()
            except Exception:
                used, window = 0, 0
            if window and window > 0:
                return min(1.0, max(0.0, used / window))
        current = getattr(self.dialog, "current", None)
        window = getattr(getattr(self.dialog, "config", None), "context_tokens", 0) or 0
        if current is None or window <= 0:
            return 0.0
        return min(1.0, max(0.0, current.context_tokens / window))

    def lamp_color(self):
        """亮灯的颜色：待确认是琥珀（浅色主题下提亮到读作「亮」），其余是白。"""
        if self._state != WAITING:
            return QColor(LAMP_ON)
        color = QColor(theme.WARNING)
        return color.lighter(125) if theme.current_theme() == "light" else color

    # --------------------------------------------------------------- elevation

    @property
    def _scale_target(self):
        return self.WAIT_SCALE if self._state == WAITING else 1.0

    def _pending_motion(self):
        return self._elev != self._elev_target or self._scale != self._scale_target

    def _advance(self):
        moved = self._approach("_elev", self._elev_target, self._ELEV_STEP)
        moved |= self._approach("_scale", self._scale_target, self._SCALE_STEP)
        if moved:
            self._update_mask()
        return moved or self._state in _BREATH_SECONDS

    def _approach(self, name, target, step):
        """让名为 name 的量向 target 走一步；已经到位返回 False。"""
        current = getattr(self, name)
        if current == target:
            return False
        gap = target - current
        setattr(self, name, target if abs(gap) <= step else current + math.copysign(step, gap))
        return True

    def _lift(self):
        """球体与环的纵向偏移：悬停上浮 2px，按下下沉 0.5px。"""
        return -2.0 * max(self._elev, 0.0) + 1.0 * max(-self._elev, 0.0)

    def _tilt(self):
        """环的旋转角：悬停时从 -18° 抬到 -12°，做出视差。"""
        return self.RING_TILT + (self.RING_TILT_HOVER - self.RING_TILT) * max(self._elev, 0.0)

    def _shadow(self):
        """当前投影参数：在静止、悬停、按下三组之间按升降量插值。"""
        rest = self._SHADOW_REST
        if self._elev >= 0.0:
            other, share = self._SHADOW_HOVER, self._elev
        else:
            other, share = self._SHADOW_PRESS, -self._elev / 0.5
        return tuple(a + (b - a) * share for a, b in zip(rest, other))

    def _rest(self):
        """重新出现时不带上一轮的悬停、按下与放大状态。"""
        self._hover = False
        self._elev = self._elev_target = 0.0
        self._scale = self._scale_target
        self._update_mask()

    # --------------------------------------------------------------- visibility

    def set_wanted(self, wanted):
        """状态机要求浮标出现或收起；真正显隐还要看主窗口、应用激活与上层窗口。"""
        self._wanted = bool(wanted)
        if self._wanted:
            self._poll.start()
        else:
            self._poll.stop()
        self._sync_visibility()

    def _sync_visibility(self, *_args):
        try:
            if self._wanted and self._allowed():
                if self._press is None:
                    # 拖动途中不自检位置，否则低频自检会把浮标拉回上一次记住的位置。
                    self._place()
                if not self.isVisible():
                    self._rest()
                    self.show()
            elif self.isVisible():
                self.hide()
        except RuntimeError:
            # 事件投递期间浮标或主窗口的 C++ 对象可能已销毁。
            pass

    def _allowed(self):
        host = self.host
        if host is None or sip.isdeleted(host) or not host.isVisible() or host.isMinimized():
            return False
        if not self._app_active():
            return False
        return not layer_blocked(host)

    def _app_active(self):
        app = QApplication.instance()
        return app is not None and app.applicationState() == Qt.ApplicationActive

    def eventFilter(self, watched, event):
        try:
            if watched is self.host and event.type() in (QEvent.Show, QEvent.Hide, QEvent.WindowStateChange):
                self._sync_visibility()
        except RuntimeError:
            pass
        return False

    # ----------------------------------------------------------------- position

    def _place(self):
        saved = self._read_position()
        self.move(self._clamp(saved if saved is not None else self._default_position()))

    def _default_position(self):
        """主窗口右下角内侧：避开画布右上角的工具条。"""
        host = self.host
        if host is None or sip.isdeleted(host):
            return QPoint(0, 0)
        return host.mapToGlobal(QPoint(host.width() - self.WIDTH - _MARGIN,
                                       host.height() - self.HEIGHT - _MARGIN))

    def _read_position(self):
        if self._settings is None:
            return None
        try:
            raw = self._settings.value(_POSITION_KEY)
        except (RuntimeError, TypeError):
            return None
        if not raw:
            return None
        try:
            x, y = (int(part) for part in str(raw).split(","))
        except (TypeError, ValueError):
            return None
        return QPoint(x, y)

    def _save_position(self):
        if self._settings is None:
            return
        try:
            self._settings.setValue(_POSITION_KEY, f"{self.x()},{self.y()}")
        except (RuntimeError, TypeError):
            pass

    def _clamp(self, point):
        center = point + QPoint(self.WIDTH // 2, self.HEIGHT // 2)
        screen = QApplication.screenAt(center) or QApplication.primaryScreen()
        if screen is None:
            return point
        area = screen.availableGeometry()
        return QPoint(min(max(point.x(), area.left()), area.right() - self.WIDTH + 1),
                      min(max(point.y(), area.top()), area.bottom() - self.HEIGHT + 1))

    # ------------------------------------------------------------------ pointer

    def enterEvent(self, event):
        self._hover = True
        self._elev_target = -0.5 if self._press is not None else 1.0
        self._animate()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self._elev_target = -0.5 if self._press is not None else 0.0
        self._animate()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._press = event.globalPos()
            self._offset = event.globalPos() - self.pos()
            self._moved = False
            self._elev_target = -0.5
            self._animate()
            event.accept()
            return
        if event.button() == Qt.RightButton:
            self._menu().exec_(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._press is None:
            super().mouseMoveEvent(event)
            return
        delta = event.globalPos() - self._press
        limit = QApplication.startDragDistance()
        if not self._moved and (abs(delta.x()) >= limit or abs(delta.y()) >= limit):
            self._moved = True
        if self._moved:
            self.move(self._clamp(event.globalPos() - self._offset))
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.LeftButton and self._press is not None:
            moved, self._press = self._moved, None
            self._elev_target = 1.0 if self._hover else 0.0
            self._animate()
            if moved:
                self._save_position()
            else:
                self.open_requested.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def _menu(self):
        menu = QMenu(self)
        menu.setStyleSheet(theme.context_menu_qss())
        menu.addAction("打开 Agent 窗口", self.open_requested.emit)
        waiting = _dialog_waiting_sessions(self.dialog)
        if waiting:
            menu.addAction(f"查看等待确认的会话（{len(waiting)}）", self.open_requested.emit)
        menu.addAction("隐藏浮标", self.hide_requested.emit)
        return menu

    # --------------------------------------------------------------------- mask

    def _update_mask(self):
        """命中区 = 球体 + 光晕边 + 环 + 投影；四周的透明留白不挡画布点击。"""
        scale = self._scale
        cx, cy = self.CENTER_X, self.CENTER_Y + self._lift()
        reach = (self.RADIUS + self.HALO + 1) * scale
        region = QRegion(self._ellipse_polygon(cx, cy, reach, reach, 0.0))
        region = region.united(QRegion(self._ellipse_polygon(
            cx, cy + self.RING_DROP * scale, (self.RING_A + 2.5) * scale, (self.RING_B + 2.5) * scale,
            self._tilt())))
        ox, oy, rx, ry, _alpha = self._shadow()
        region = region.united(QRegion(self._ellipse_polygon(
            self.CENTER_X + ox * scale, self.CENTER_Y + oy * scale, (rx + 1) * scale, (ry + 1) * scale, 0.0)))
        self.setMask(region)

    @staticmethod
    def _ellipse_polygon(cx, cy, rx, ry, angle):
        """旋转后的椭圆轮廓（QRegion 的输入）；与 QPainter.rotate 用同一套矩阵。"""
        radians = math.radians(angle)
        cos, sin = math.cos(radians), math.sin(radians)
        points = QPolygon()
        for step in range(48):
            theta = 2 * math.pi * step / 48
            x, y = rx * math.cos(theta), ry * math.sin(theta)
            points.append(QPoint(round(cx + x * cos - y * sin), round(cy + x * sin + y * cos)))
        return points

    # ------------------------------------------------------------------ drawing

    @staticmethod
    def _used_span(share, front):
        """占用弧在当前半环里的角度范围（度）；空区间表示这一半没有占用。

        占用弧从环的左端（180°）起、沿 Qt 角度递增方向扫 360°·占比：先经过前半段
        （左→下→右），超过一半后进入后半段（右→上→左）。
        """
        end = 180.0 + 360.0 * min(1.0, max(0.0, share))
        if front:
            return 180.0, min(360.0, end)
        return 0.0, min(180.0, end - 360.0)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        cx, cy = self.CENTER_X, self.CENTER_Y + self._lift()
        body = QColor(theme.TEXT_2)
        self._paint_shadow(painter)
        self._paint_ring(painter, cx, cy, front=False)
        self._paint_body(painter, cx, cy, body)
        self._paint_lamp(painter, cx, cy, body)
        self._paint_ring(painter, cx, cy, front=True)

    def _paint_shadow(self, painter):
        ox, oy, rx, ry, alpha = self._shadow()
        painter.save()
        painter.translate(self.CENTER_X + ox * self._scale, self.CENTER_Y + oy * self._scale)
        painter.scale(rx * self._scale, ry * self._scale)
        gradient = QRadialGradient(QPointF(0.0, 0.0), 1.0)
        gradient.setColorAt(0.0, QColor(0, 0, 0, round(alpha)))
        gradient.setColorAt(0.6, QColor(0, 0, 0, round(alpha * 0.55)))
        gradient.setColorAt(1.0, QColor(0, 0, 0, 0))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawEllipse(QPointF(0.0, 0.0), 1.0, 1.0)
        painter.restore()

    def _paint_ring(self, painter, cx, cy, front):
        scale = self._scale
        a, b = self.RING_A * scale, self.RING_B * scale
        box = QRectF(-a, -b, 2 * a, 2 * b)
        width = (2.6 if front else 1.8) * scale
        track = QColor(theme.TEXT_3)
        track.setAlpha(110)
        painter.save()
        painter.translate(cx, cy + self.RING_DROP * scale)
        painter.rotate(self._tilt())
        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(track, width, Qt.SolidLine, Qt.FlatCap))
        painter.drawArc(box, (180 if front else 0) * 16, 180 * 16)
        start, end = self._used_span(self._share, front)
        if end > start:
            painter.setPen(QPen(QColor(theme.TEXT_1), width, Qt.SolidLine, Qt.RoundCap))
            painter.drawArc(box, round(start * 16), round((end - start) * 16))
        painter.restore()

    def _paint_body(self, painter, cx, cy, body):
        radius = self.RADIUS * self._scale
        gradient = QRadialGradient(QPointF(cx - 0.32 * radius, cy - 0.36 * radius), 1.45 * radius)
        gradient.setColorAt(0.0, body.lighter(165))
        gradient.setColorAt(0.45, body)
        gradient.setColorAt(1.0, body.darker(175))
        painter.setPen(Qt.NoPen)
        painter.setBrush(gradient)
        painter.drawEllipse(QPointF(cx, cy), radius, radius)
        # 左上的小高光。
        painter.save()
        painter.translate(cx - 0.38 * radius, cy - 0.45 * radius)
        painter.rotate(-35)
        painter.setBrush(QColor(255, 255, 255, 110))
        painter.drawEllipse(QPointF(0.0, 0.0), 0.17 * radius, 0.10 * radius)
        painter.restore()

    def _paint_lamp(self, painter, cx, cy, body):
        scale = self._scale
        centre = QPointF(cx, cy)
        lens = self.LENS * scale
        bezel = lens + self.BEZEL * scale
        level = self._level
        lit = self.lamp_color()
        painter.setPen(Qt.NoPen)
        painter.setBrush(body.darker(220))
        painter.drawEllipse(centre, bezel, bezel)
        if level > 0.0:
            reach = (self.RADIUS + self.HALO) * scale
            gradient = QRadialGradient(centre, reach)
            glow = QColor(lit)
            glow.setAlpha(round(130 * level))
            gradient.setColorAt(0.0, glow)
            gradient.setColorAt(bezel / reach, glow)
            gradient.setColorAt(1.0, QColor(lit.red(), lit.green(), lit.blue(), 0))
            painter.setBrush(gradient)
            painter.drawEllipse(centre, reach, reach)
        painter.setBrush(_mix(body.darker(190), lit, level))
        painter.drawEllipse(centre, lens, lens)
        # 透镜上的一枚弱高光：灭的时候也看得出是玻璃。
        painter.save()
        painter.translate(cx - 0.35 * lens, cy - 0.40 * lens)
        painter.rotate(-35)
        painter.setBrush(QColor(255, 255, 255, 40))
        painter.drawEllipse(QPointF(0.0, 0.0), 0.30 * lens, 0.18 * lens)
        painter.restore()


class AgentStateMark(_StateGlyph):
    """顶部栏 Agent 按钮上的状态标记：与浮标同款的小灯，只有浮标被隐藏时才出现。"""

    SIZE = 8
    DIAMETER = 6

    def __init__(self, button):
        super().__init__(button)
        self.setFixedSize(self.SIZE, self.SIZE)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        self._dialog = None
        button.installEventFilter(self)
        self.hide()

    def bind(self, dialog):
        if self._dialog is not None:
            try:
                self._dialog.activity_changed.disconnect(self._sync)
            except (TypeError, RuntimeError):
                pass
        self._dialog = dialog
        if dialog is not None:
            dialog.activity_changed.connect(self._sync)
        self._sync()

    def _sync(self, *_args):
        dialog = self._dialog
        if dialog is None:
            self._set_state(IDLE)
            self.hide()
            return
        state, _detail = dialog.activity()
        self._set_state(state)
        self.setVisible(dialog.surface == "hidden" and state != IDLE)

    def _reposition(self):
        button = self.parentWidget()
        if button is None:
            return
        self.move(button.width() - self.SIZE - 5, (button.height() - self.SIZE) // 2)

    def eventFilter(self, watched, event):
        if watched is self.parentWidget() and event.type() in (QEvent.Resize, QEvent.Show):
            self._reposition()
        return False

    def showEvent(self, event):
        super().showEvent(event)
        self._reposition()

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        # 标记画在工具栏底色上而不是球体上，所以亮灯用 theme.TEXT_1 而不是白色。
        color = QColor(theme.WARNING) if self._state == WAITING else QColor(theme.TEXT_1)
        color.setAlpha(round(255 * self._level))
        painter.setPen(Qt.NoPen)
        painter.setBrush(color)
        painter.drawEllipse(QRectF(self.rect()).center(), self.DIAMETER / 2, self.DIAMETER / 2)


def attach_state_mark(button, dialog):
    """在顶部栏 Agent 按钮上挂状态标记；重复调用复用同一个并改绑新的对话框。"""
    mark = button.findChild(AgentStateMark)
    if mark is None:
        mark = AgentStateMark(button)
    mark.bind(dialog)
    return mark
