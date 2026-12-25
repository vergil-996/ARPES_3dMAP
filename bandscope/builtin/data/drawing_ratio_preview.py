"""绘制比例窗口的显示映射和三维预览。所有坐标、区间统一按 X、Y、E 排列。"""
from __future__ import annotations

import math
from collections.abc import Mapping

import numpy as np
from PyQt5.QtCore import QPointF, QRectF, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QImage, QPainter, QPen, QPolygonF, QTransform
from PyQt5.QtWidgets import QWidget

from bandscope.builtin.data.drawing_ratio_controls import focus_color
from bandscope.core.display_style import (
    new_display_style, normalize_display_smoothing, resolved_display_style,
)
from bandscope.core.drawing_ratio import world_spacing
from bandscope.processing import display_transfer as transfer
from bandscope.processing.local_enhancement import finite_range
from bandscope.rendering import slice_locator as locator
from bandscope.rendering.color_mapping import get_colormap
from bandscope.rendering.local_enhancement import display_rgba
from bandscope.ui import theme


class RatioDisplay:
    """四图共用完整预览体的强度范围，避免切换截面时颜色标尺跳变。"""

    def __init__(self, volume, params):
        params = params or {}
        self.flip_e = bool(params.get("e_flipped", False))
        self.smoothing = normalize_display_smoothing(params.get("display_smoothing"))
        raw = params.get("display_style")
        self.style = resolved_display_style(dict(raw)) if isinstance(raw, Mapping) else new_display_style()
        try:
            self.cmap = get_colormap(
                params.get("colormap"), fallback_snapshot=params.get("colormap_snapshot"),
            )
        except (TypeError, ValueError):
            self.cmap = get_colormap(None)
        enhancement = params.get("local_enhancement") or {}
        locked = enhancement.get("background_locked_range")
        try:
            low, high = map(float, locked)
            if not (math.isfinite(low) and math.isfinite(high) and low < high):
                locked = None
            else:
                locked = (low, high)
        except (TypeError, ValueError):
            locked = None
        data_range = locked or finite_range(volume, self.style)
        self.info = transfer.level_info(
            data_range, self.style["levels"], colormap_range=self.style["colormap_range"],
        )

    def _channels(self, values, view):
        return transfer.channels(
            values, self.info, self.style["opacity_mode"], view=view, style=self.style,
        )

    def rgba(self, image):
        """按主画布二维规则着色，缺失值透明，图像朝向由调用方控制。"""
        color, alpha = self._channels(image, "2d")
        return display_rgba(color, alpha, self.cmap)

    def volume_channels(self, volume):
        """保留浮点不透明度，等实际投影步长确定后再量化。"""
        color, alpha = self._channels(volume, "3d")
        return self.cmap(color, bytes=True), alpha


def _composite_volume(channels, projection, direction, lengths, full_shape):
    """沿视线采样最密的轴从后向前合成切片，复用主画布的体素颜色和消光距离。

    预览使用 Qt 光栅合成，不依赖 OpenGL 上下文。每一层的仿射投影和定位面
    来自同一相机，旋转时数据、线框和区间同步移动。
    """
    colors, alpha = channels
    # 极扁的数据体应当沿薄轴堆叠，否则相邻层会在投影上分开，出现条纹。
    normal = int(np.argmax(np.abs(direction) * alpha.shape / lengths))
    y_axis, x_axis = (axis for axis in range(3) if axis != normal)
    depth = alpha.shape[normal]
    cosine = float(direction[normal])
    step = lengths[normal] / (depth * abs(cosine))
    reference = transfer.opacity_reference_distance(full_shape, world_spacing(full_shape, lengths))
    opacity = transfer.rebase_opacity(alpha, reference, step)
    # 薄轴上的单步消光可低于 1/255，合成后才转为屏幕色深。
    rgba = np.moveaxis(colors, normal, 0).astype(np.uint16, order="C")
    rgba *= 257
    rgba[..., 3] = np.rint(65535 * np.moveaxis(opacity, normal, 0)).astype(np.uint16)
    height, width = rgba.shape[1:3]
    # 一层位于其体素中心。投影步长采用完整世界长度，降采样后仍贴合外框。
    steps = projection.matrix[:, :3] * (np.asarray(lengths) / alpha.shape)
    x, y = steps[:, x_axis], steps[:, y_axis]
    result = QImage(*projection.size, QImage.Format_RGBA64_Premultiplied)
    result.fill(Qt.transparent)
    painter = QPainter(result)
    try:
        painter.setRenderHint(QPainter.SmoothPixmapTransform)
        order = range(depth) if cosine >= 0 else reversed(range(depth))
        for index in order:
            origin = projection.matrix[:, 3] + (index + 0.5) * steps[:, normal]
            painter.setTransform(QTransform(*x, *y, *origin))
            layer = QImage(rgba[index].data, width, height, 8 * width, QImage.Format_RGBA64)
            painter.drawImage(0, 0, layer)
    finally:
        painter.end()
    return result


class BoxPreview(QWidget):
    """可旋转的三维体预览；区间变化只重画标记，不重新计算体数据。"""

    cameraCommitted = pyqtSignal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(170, 140)
        self.setCursor(Qt.OpenHandCursor)
        self._direction, self._up = locator.default_orientation()
        self._drag_origin = None
        self._volume = self._small = self._display = self._channels = None
        self._image = self._projection = self._frame = None
        self._lengths = self._full_shape = None
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(80)
        self._render_timer.timeout.connect(self._refine)

    def set_scene(self, *, lengths, planes, labels, volume, full_shape, display, active_axis):
        lengths, full_shape = tuple(lengths), tuple(full_shape)
        changed = volume is not self._volume
        if changed:
            self._volume = volume
            self._small = None
        if changed or display is not self._display:
            self._display = display
            self._channels = None
        geometry_changed = lengths != self._lengths or full_shape != self._full_shape
        if geometry_changed:
            self._lengths, self._full_shape = lengths, full_shape
            # 每个逻辑轴用首、尾两个点表达，切片位置可直接使用 [0, 1] 分数。
            self._frame = locator.LocatorFrame(
                origin_index=(0, 0, 0), spacing=lengths, small_shape=(2, 2, 2),
                strides=(1, 1, 1), full_shape=(2, 2, 2),
            )
        self._planes = tuple(planes)
        self._labels = tuple(labels)
        self._active_axis = active_axis
        if geometry_changed or self._channels is None:
            self._invalidate()
        else:
            self.update()

    def apply_theme(self):
        self.update()

    def angles(self):
        x, y, z = self._direction
        return math.degrees(math.atan2(y, x)), math.degrees(math.atan2(z, math.hypot(x, y)))

    def set_angles(self, azimuth, elevation):
        self._direction, self._up = locator.default_orientation(azimuth=azimuth, elevation=elevation)
        self._invalidate()

    def _invalidate(self):
        self._image = None
        if self.isVisible():
            self._render_timer.start()
        self.update()

    def _refine(self):
        self._image = None
        self.update()

    def _render_volume(self):
        if self._small is None:
            self._small, _ = locator.downsample_volume(self._volume, max_axis=64)
        if self._channels is None:
            self._channels = self._display.volume_channels(self._small)
        width, height = self.width(), self.height()
        camera = locator.camera_from_orientation(
            self._frame, self._direction, self._up, margin=1.12 * max(1., height / width),
        )
        self._projection = locator.parallel_projection(camera, (width, height))
        # 动作中降低光栅分辨率，线框和定位面始终使用完整逻辑尺寸。
        cap = 180 if self._render_timer.isActive() else 560
        scale = min(self.devicePixelRatioF(), cap / min(width, height))
        size = (round(width * scale), round(height * scale))
        projection = locator.parallel_projection(camera, size)
        self._image = _composite_volume(
            self._channels, projection, self._direction, self._lengths, self._full_shape,
        )

    def _draw_guides(self, painter):
        project = self._projection.project
        corners = project(self._frame.box_corners())
        stroke = QColor(theme.TEXT_2)
        stroke.setAlpha(145)
        painter.setPen(QPen(stroke, 1.0))
        for index, start in enumerate(corners):
            for bit in (1, 2, 4):
                if not index & bit:
                    painter.drawLine(QPointF(*start), QPointF(*corners[index | bit]))
        for axis in sorted(range(3), key=lambda a: a == self._active_axis):
            active = axis == self._active_axis
            color = QColor(focus_color() if active else theme.TEXT_2)
            color.setAlpha(225 if active else 102)
            for fraction in dict.fromkeys(self._planes[axis]):
                points = project(self._frame.plate_corners(axis, fraction))
                face = QPolygonF([QPointF(*point) for point in points])
                if active:
                    halo = QColor(theme.CANVAS_BG)
                    halo.setAlpha(140)
                    painter.setPen(QPen(halo, 3.0))
                    painter.drawPolygon(face)
                painter.setPen(QPen(color, 1.5 if active else 1.0))
                painter.drawPolygon(face)
        center = np.array((self.width(), self.height())) / 2
        font = self.font()
        font.setPixelSize(12)
        painter.setFont(font)
        painter.setPen(QColor(theme.TEXT_1))
        occupied = []
        for axis, label in enumerate(self._labels):
            endpoint = corners[4 >> axis]
            offset = endpoint - center
            x, y = endpoint + 11 * offset / max(1., np.linalg.norm(offset))
            x = min(max(10, x), self.width() - 10)
            y = min(max(10, y), self.height() - 10)
            # 极端比例下两个轴端点在屏幕上几乎重合。优先横向错开标签。
            for dx, dy in ((0, 0), (16, 0), (-16, 0), (0, 18), (0, -18)):
                rect = QRectF(x - 7 + dx, y - 8 + dy, 14, 16)
                if QRectF(self.rect()).contains(rect) and not any(rect.intersects(r) for r in occupied):
                    occupied.append(rect)
                    painter.drawText(rect, Qt.AlignCenter, label)
                    break

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), QColor(theme.CANVAS_BG))
            if self._frame is None or not self.width() or not self.height():
                return
            if self._image is None:
                self._render_volume()
            painter.setRenderHints(QPainter.Antialiasing | QPainter.SmoothPixmapTransform)
            painter.drawImage(self.rect(), self._image)
            self._draw_guides(painter)
        finally:
            painter.end()

    def resizeEvent(self, event):
        self._invalidate()
        super().resizeEvent(event)

    def hideEvent(self, event):
        self._render_timer.stop()
        self._image = None
        self._drag_origin = None
        self.setCursor(Qt.OpenHandCursor)
        super().hideEvent(event)

    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return super().mousePressEvent(event)
        self._drag_origin = event.pos()
        self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event):
        if self._drag_origin is None:
            return super().mouseMoveEvent(event)
        delta = event.pos() - self._drag_origin
        self._drag_origin = event.pos()
        angles = locator.trackball_drag_angles(delta.x(), -delta.y(), (self.width(), self.height()))
        self._direction, self._up = locator.trackball_rotate(self._direction, self._up, *angles)
        self._invalidate()

    def mouseReleaseEvent(self, event):
        if self._drag_origin is None or event.button() != Qt.LeftButton:
            return super().mouseReleaseEvent(event)
        self._drag_origin = None
        self.setCursor(Qt.OpenHandCursor)
        self.cameraCommitted.emit(*self.angles())
