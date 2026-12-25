"""绘制比例窗口中的二维切片与右上角拉伸手柄。"""
from __future__ import annotations

from functools import lru_cache

import numpy as np
from matplotlib.ticker import MaxNLocator
from PyQt5.QtCore import QPointF, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QPainter, QPen
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.data.drawing_ratio_controls import focus_color
from bandscope.core.drawing_ratio import RATIO_MAX, RATIO_MIN, WORLD_SPAN
from bandscope.ui import theme


def _tick_text(value):
    label = f"{value:.4g}"
    if len(label) <= 7:
        return label
    # 纵轴标签靠右对齐，过长的小数会把左侧负号裁掉。
    mantissa, power = f"{value:.2e}".split("e")
    return f"{mantissa.rstrip('0').rstrip('.')}e{int(power)}"


@lru_cache(maxsize=64)
def _ticks(start, end, bins):
    """保留坐标原来的方向，按画幅给数字留出空间。"""
    if not np.isfinite((start, end)).all():
        return ()
    if bins < 2 or start == end:
        return ((0.5, _tick_text(start / 2 + end / 2)),)
    values = MaxNLocator(nbins=bins, min_n_ticks=2).tick_values(start, end)
    ticks = []
    for value in values:
        fraction = (value - start) / (end - start)
        if -1e-8 <= fraction <= 1 + 1e-8:
            if abs(value) < 1e-12 * abs(end - start):
                value = 0.0
            ticks.append((fraction, _tick_text(value)))
    return tuple(ticks)


class SliceView(QWidget):
    """显示一张 RGBA 切片。拉伸信号中的两轴均为绝对世界长度。"""

    stretchRequested = pyqtSignal(float, float)

    def __init__(self, horizontal, vertical, parent=None):
        super().__init__(parent)
        self.horizontal, self.vertical = horizontal, vertical
        self.default_ratio = True
        self._active = False
        self._hover = False
        self._drag = None
        self._image = QImage()
        self._smooth = False
        self._extent = (0.0, 1.0, 0.0, 1.0)
        self._units = ("", "")
        self._reference = self._lengths = (WORLD_SPAN, WORLD_SPAN)
        self._scale = None
        self.setMinimumSize(156, 140)
        self.setMouseTracking(True)
        self.setAccessibleName(f"{horizontal}–{vertical} 切片")
        self.setAccessibleDescription("选中后拖动右上角调整绘制比例")

    def set_image(self, rgba, extent, units, *, smoothing="off"):
        # 数据按 (水平，竖直，通道) 存储，QImage 则从左上角逐行读取。
        pixels = np.ascontiguousarray(rgba[:, ::-1, :].transpose(1, 0, 2), dtype=np.uint8)
        height, width = pixels.shape[:2]
        self._image = QImage(
            pixels.data, width, height, 4 * width, QImage.Format_RGBA8888
        ).copy()
        self._extent = tuple(float(value) for value in extent)
        self._units = tuple(units)
        self._smooth = smoothing != "off"
        self.update()

    def set_reference_lengths(self, width, height):
        self._reference = (width, height)

    def set_lengths(self, width, height):
        self._lengths = (width, height)
        if self._drag is None and (not self._active or self._lengths == self._reference):
            self._scale = None
        self.update()

    def set_active(self, active):
        self._active = active
        if not active:
            self._drag = None
            self._set_hover(False)
        self.update()

    def set_default_ratio(self, is_default):
        self.default_ratio = is_default
        self.update()

    def apply_theme(self):
        self.update()

    def resizeEvent(self, event):
        self._scale = None
        super().resizeEvent(event)

    def _viewport(self):
        # 用同一正方形作为三幅切片的默认基准，坐标文字与图像整体居中。
        side = min(self.width() - 92, self.height() - 67) * 0.83
        left = max(66.0, (self.width() - side) / 2 + 20)
        bottom = (self.height() + side) / 2 - 12
        bounds = QRectF(left, 16, self.width() - left - 26, bottom - 16)
        return bounds, side / WORLD_SPAN

    def plot_rect(self):
        """固定左下角，保留上侧和右侧拖动空间，所有距离均使用 Qt 逻辑像素。"""
        bounds, default_scale = self._viewport()
        w, h = self._lengths
        # 三张图默认共用比例尺。只有真正超出可用区域时才等比缩小。
        scale = min(self._scale or default_scale, bounds.width() / w, bounds.height() / h)
        return QRectF(bounds.left(), bounds.bottom() - h * scale, w * scale, h * scale)

    def _draw_axes(self, painter, box):
        x0, x1, y0, y1 = self._extent
        x, y = box.left(), box.bottom()
        font = self.font()
        font.setPixelSize(11)
        painter.setFont(font)
        painter.setPen(QColor(theme.TEXT_2))
        for fraction, text in _ticks(x0, x1, min(6, int(box.width() / 58))):
            px = x + fraction * box.width()
            painter.drawLine(QPointF(px, y + 1), QPointF(px, y + 4))
            painter.drawText(QRectF(px - 28, y + 5, 56, 15), Qt.AlignCenter, text)
        for fraction, text in _ticks(y0, y1, min(6, int(box.height() / 35))):
            py = y - fraction * box.height()
            painter.drawLine(QPointF(x - 1, py), QPointF(x - 4, py))
            painter.drawText(QRectF(x - 51, py - 8, 44, 16), Qt.AlignRight | Qt.AlignVCenter, text)

        font.setPixelSize(12)
        font.setWeight(font.Medium)
        painter.setFont(font)
        painter.setPen(QColor(theme.TEXT_1))
        for axis, unit, length in (
            (self.horizontal, self._units[0], box.width()),
            (self.vertical, self._units[1], box.height()),
        ):
            text = f"{axis} ({unit})" if unit else axis
            painter.save()
            if axis == self.horizontal:
                painter.translate(box.center().x(), y + 29)
            else:
                painter.translate(x - 56, box.center().y())
                painter.rotate(-90)
            span = max(70, length)
            label = painter.fontMetrics().elidedText(text, Qt.ElideRight, int(span))
            painter.drawText(QRectF(-span / 2, -9, span, 18), Qt.AlignCenter, label)
            painter.restore()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(theme.CANVAS_BG))
        box = self.plot_rect()
        painter.setRenderHint(QPainter.SmoothPixmapTransform, self._smooth)
        painter.drawImage(box, self._image)
        painter.setRenderHint(QPainter.Antialiasing)
        self._draw_axes(painter, box)
        if self._active:
            if self.default_ratio and (self._hover or self._drag):
                painter.setPen(QPen(QColor("#FF9F1C"), 1.25, Qt.DashLine))
                painter.drawLine(box.bottomLeft(), box.topRight())
            painter.setPen(QPen(QColor(theme.CANVAS_BG), 1.5))
            painter.setBrush(QColor(focus_color()))
            painter.drawEllipse(box.bottomLeft(), 3.0, 3.0)
            painter.translate(box.topRight())
            radius = 10.5 if self._hover or self._drag else 9.0
            painter.drawEllipse(QPointF(), radius, radius)
            painter.setPen(QPen(QColor(theme.CANVAS_BG), 1.5, Qt.SolidLine, Qt.RoundCap))
            painter.drawLine(-3, 3, 3, -3)
            for d in (-3, 3):
                painter.drawLine(d, -d, d, 0)
                painter.drawLine(d, -d, 0, -d)
        painter.end()

    def _on_handle(self, pos):
        delta = pos - self.plot_rect().topRight()
        return self._active and delta.x() ** 2 + delta.y() ** 2 <= 14 ** 2

    def _set_hover(self, hover):
        if hover != self._hover:
            self._hover = hover
            self.setCursor(Qt.SizeBDiagCursor if hover else Qt.ArrowCursor)
            self.update()

    def leaveEvent(self, event):
        if self._drag is None:
            self._set_hover(False)
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._on_handle(event.localPos()):
            self._set_hover(True)
            box = self.plot_rect()
            # 预加载的大倍率可能已缩小适配。锁定按下时实际比例尺，回拖仍跟手。
            self._scale = box.width() / self._lengths[0]
            self._drag = (event.localPos(), self._lengths, box)
            event.accept()
        else:
            super().mousePressEvent(event)

    def _stretch_to(self, pos):
        origin, lengths, box = self._drag
        delta = pos - origin
        bounds, _ = self._viewport()
        target = []
        for size, move, length, ref, limit in zip(
            (box.width(), box.height()), (delta.x(), -delta.y()), lengths, self._reference,
            (bounds.width(), bounds.height()),
        ):
            projected = length if move == 0 else length * (min(size + move, limit) / size)
            target.append(max(ref * RATIO_MIN, min(projected, ref * RATIO_MAX)))
        if tuple(target) != self._lengths:
            self.stretchRequested.emit(*target)

    def mouseMoveEvent(self, event):
        if self._drag is not None:
            self._stretch_to(event.localPos())
        else:
            self._set_hover(self._on_handle(event.localPos()))

    def mouseReleaseEvent(self, event):
        if self._drag is not None and event.button() == Qt.LeftButton:
            self._stretch_to(event.localPos())
            self._drag = None
            self._set_hover(self._on_handle(event.localPos()))
        else:
            super().mouseReleaseEvent(event)
