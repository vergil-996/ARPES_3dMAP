"""绘制比例预览的区间控件和视图焦点样式。"""
from __future__ import annotations

import numpy as np
from PyQt5.QtCore import QPointF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtWidgets import QToolTip

from bandscope.core.axis_interval import AxisSpace
from bandscope.ui import theme
from bandscope.ui.dual_range_slider import DualRangeSlider
from bandscope.ui.vector_icons import svg_icon


def focus_color():
    return "#0B759F" if theme.current_theme() == "light" else "#60D4F4"


def _color(axis):
    if axis == "T":
        return "#8254C4" if theme.current_theme() == "light" else "#C4A5FF"
    return focus_color()


def interval_icon(axis):
    """切片方向用截面表示，独立的扫描轴用一叠帧表示。"""
    accent = _color(axis)
    if axis == "T":
        paths = f"""
            <rect x="4" y="6" width="14" height="18" rx="2"/>
            <path d="M21 8h2v14h-2 M26 10h1v10h-1"/>
            <path d="M5 15h3l2-4 2 8 2-4h3" stroke="{accent}" stroke-width="1.8"/>
        """
    else:
        plane = {
            "E": "M3 15l12-6 12 6-12 6z",
            "Y": "M9 5l12 6v14L9 19z",
            "X": "M21 5 9 11v14l12-6z",
        }[axis]
        paths = f"""
            <path d="M3 8 15 2l12 6v14l-12 6-12-6z M3 8l12 6 12-6 M15 14v14"/>
            <path d="{plane}" fill="{accent}" fill-opacity=".32" stroke="{accent}"/>
        """
    return svg_icon(f"""
        <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 30 30" fill="none"
             stroke="{theme.TEXT_2}" stroke-width="1.35" stroke-linejoin="round"
             stroke-linecap="round">{paths}</svg>""")


class PreviewSlider(DualRangeSlider):
    """按采样点选闭区间，平移时保留帧数。物理坐标仅用于只读提示。"""

    intervalChanged = pyqtSignal(int, int)
    TRACK_Y = 18
    CENTER_HANDLE_Y = TRACK_Y
    SIDE_MARGIN = 12

    def __init__(self, parent=None):
        super().__init__(parent, editable=False)
        self.setFixedHeight(2 * self.TRACK_Y)
        self.setFocusPolicy(Qt.StrongFocus)
        self.endpointPreview.connect(self._move_endpoint)
        self.centerPreview.connect(self._move_center)
        self._split_from = None
        self._grab_offset = 0.0
        self.axis_key = ""

    def bind(self, axis, coordinates, unit, interval):
        self.axis_key = axis
        self._coordinates = np.asarray(coordinates).reshape(-1)
        self._unit = unit
        self._drag_mode = self._hovered = self._split_from = None
        # 扫描轴允许非均匀甚至降序，拖动时仍严格按原始帧顺序取样。
        self._space = AxisSpace(axis, np.arange(self._coordinates.size), source="index")
        self.setAccessibleName("扫描轴区间" if axis == "T" else f"{axis} 轴切片区间")
        self._set_indices(*interval, notify=False)

    def selected_indices(self):
        return int(self._interval.low), int(self._interval.up)

    def is_dragging(self):
        return self._drag_mode is not None

    def set_indices(self, low, up):
        self._set_indices(low, up, notify=True)

    def _set_indices(self, low, up, *, notify):
        last = self._space.sample_count - 1
        lo, hi = sorted(max(0, min(round(v), last)) for v in (low, up))
        if notify and (lo, hi) == self.selected_indices():
            return
        interval = self._space.as_interval(low=lo, up=hi)
        interval.set_locked(False)
        self.sync(self._space, interval, enabled=last > 0)
        values = [f"{self._coordinates[i]:.6g}" for i in dict.fromkeys((lo, hi))]
        text = f"{self.accessibleName()}  {' – '.join(values)} {self._unit}".strip()
        self.setToolTip(text)
        self.setAccessibleDescription(text)
        if notify:
            self.intervalChanged.emit(lo, hi)

    def _target_at(self, position):
        low, up = self.handle_center("low"), self.handle_center("up")
        x = position.x()
        margin = min(9, (up - low) / 3)
        if low + margin < x < up - margin:
            return "center"
        return "low" if x < (low + up) / 2 else "up"

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if self._drag_mode is None:
            return
        self._grab_offset = 0.0
        if self._drag_mode != "center":
            distance = abs(event.pos().x() - self.handle_center(self._drag_mode))
            if distance <= 13:
                # 端点重合时两个可见手柄会向外让开；单击手柄不应改变选区。
                self._grab_offset = getattr(self._interval, self._drag_mode) - self._drag_origin
        if self._interval.length == 0:
            self._split_from = int(self._interval.low)
        self.setCursor(Qt.ClosedHandCursor if self._drag_mode == "center" else Qt.SizeHorCursor)

    def _move_endpoint(self, endpoint, value):
        if self._drag_mode and self._space.minimum < value < self._space.maximum:
            value += self._grab_offset
        lo, hi = self.selected_indices()
        if self._split_from is not None:
            # 同一点按下，向左或向右拖均可直接展开，不需要额外解锁。
            self.set_indices(self._split_from, value)
        elif endpoint == "low":
            self.set_indices(min(hi, value), hi)
        else:
            self.set_indices(lo, max(lo, value))

    def _move_center(self, value):
        lo, hi = self.selected_indices()
        delta = max(-lo, min(round(value - self._interval.center), self._space.sample_count - 1 - hi))
        self.set_indices(lo + delta, hi + delta)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        if self._drag_mode is not None:
            QToolTip.showText(self.mapToGlobal(event.pos()), self.toolTip(), self)
        else:
            self.setCursor(Qt.OpenHandCursor if self._hovered == "center" else Qt.SizeHorCursor)

    def mouseReleaseEvent(self, event):
        if self._drag_mode and event.button() == Qt.LeftButton:
            x = event.pos().x()
            if self._drag_mode == "center":
                self._move_center(self._drag_center + self._value_for(x) - self._drag_origin)
            else:
                self._move_endpoint(self._drag_mode, self._value_for(x))
            self._split_from = None
            QToolTip.hideText()
            self.setCursor(Qt.ArrowCursor)
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() not in (Qt.Key_Left, Qt.Key_Right):
            return super().keyPressEvent(event)
        step = -1 if event.key() == Qt.Key_Left else 1
        if event.modifiers() & Qt.ShiftModifier:
            endpoint = "low" if event.modifiers() & Qt.ControlModifier else "up"
            self._move_endpoint(endpoint, getattr(self._interval, endpoint) + step)
        else:
            self._move_center(self._interval.center + step)
        event.accept()

    def paintEvent(self, _event):
        if self._interval is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        accent = QColor(_color(self.axis_key))
        lo, hi = self.handle_center("low"), self.handle_center("up")
        y = self.TRACK_Y
        if not self.isEnabled():
            painter.setOpacity(0.5)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 4, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(self._track_left(), y), QPointF(self._track_right(), y))
        painter.setPen(QPen(accent, 4, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(QPointF(lo, y), QPointF(hi, y))
        # 重合时让两侧轮廓仍然可辨，中心表示实际位置。
        offset = max(0.0, (10 - (hi - lo)) / 2)
        for key, x in (("low", lo - offset), ("up", hi + offset)):
            active = (self._drag_mode or self._hovered) in (key, "center")
            r = 7.5 if active else 6.5
            painter.setPen(QPen(accent, 2.4))
            painter.setBrush(QColor(theme.BG_3))
            painter.drawEllipse(QPointF(x, y), r, r)
