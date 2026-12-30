# -*- coding: utf-8 -*-
"""2D 切片页左上角的数据体小图与切片范围标记（整块；拖拽手感与主 3D 视图一致）。"""
from __future__ import annotations

import weakref

import numpy as np
from PyQt5 import sip
from PyQt5.QtCore import QEvent, QPointF, QRectF, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPainterPath, QPen, QPolygonF
from PyQt5.QtWidgets import QWidget

import bandscope.ui.theme as theme
from bandscope.rendering.slice_locator import (
    WHEEL_STEP_DELTA, default_orientation, trackball_drag_angles, trackball_roll,
    trackball_roll_angle, trackball_rotate, trackball_zoom,
)
from bandscope.core.camera_pose import pose_from_vectors


class SliceLocatorWidget(QWidget):
    """画布左上角的叠加层：数据体小图 + 标出当前法向切片范围的整块标记。

    标记本身不参与交互。鼠标手势与主 3D 视图（VTK 默认轨迹球）完全一致：
    左键拖动旋转观察方向（仰角不夹紧，可以越极点翻面）、Ctrl+左键滚转、
    滚轮推拉距离；中键 / Shift+左键的平移不提供。

    右下角的图标收起小图，收起后左上角留一个展开按钮。收起状态只属于当前页：
    小画布默认收起，手动选择优先。换页、关页或渲染面换主（``bind_page``）
    时重置偏好，同一页切到别的视图再切回来时保留。
    """

    #: 拖动或滚轮中：相机变了，宿主据此节流重渲染。
    cameraChanged = pyqtSignal()
    #: 一次拖动落定（滚轮为停手后）：宿主据此做最后一次精确渲染。
    cameraCommitted = pyqtSignal()
    #: 收起 / 展开：宿主据此在展开时补一次渲染。
    collapsedChanged = pyqtSignal(bool)

    #: 小图（逻辑像素）的边长与面板内边距。
    IMAGE_SIZE = 148
    PADDING = 6
    #: 与画布左上角的间距。
    MARGIN = 12
    #: 滚轮停手多久后发一次落定信号（毫秒）。
    WHEEL_COMMIT_MS = 150
    #: 右下角折叠按钮的边长，以及它到面板边缘的间距（逻辑像素）。
    COLLAPSE_BUTTON_SIZE = 22
    COLLAPSE_BUTTON_INSET = 3
    #: 收起后左上角展开按钮的边长。
    EXPAND_BUTTON_SIZE = 26

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("slice_locator")
        self.setMouseTracking(True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, False)
        self._image = None
        self._projection = None
        self._frame = None
        self._space = None
        self._interval = None
        self._axis = None
        self._active = False
        self._collapsed = False
        self._manual_size = False
        #: 收起状态所属的页面标识：页变了就恢复展开（见 ``bind_page``）。
        self._page_key = ""
        #: 鼠标悬停的按钮：None / "collapse" / "expand"。
        self._hover = None
        # 相机状态：direction 是从观察中心指向相机的单位向量，view_up 与它正交。
        self._direction, self._view_up = default_orientation()
        self._zoom = 1.0
        self._flip_applied = False
        self._drag_mode = None
        self._drag_last = None
        self._wheel_delta = 0
        self._wheel_timer = QTimer(self)
        self._wheel_timer.setSingleShot(True)
        self._wheel_timer.setInterval(self.WHEEL_COMMIT_MS)
        self._wheel_timer.timeout.connect(self.cameraCommitted)
        reference = weakref.ref(self)

        def on_theme_changed(_name=None):
            # 主题信号按 Python 包装对象保活；C++ 对象可能已销毁，必须先判存活。
            widget = reference()
            if widget is not None and not sip.isdeleted(widget):
                widget.update()

        self._theme_listener = on_theme_changed
        theme.changed.connect(self._theme_listener)
        self.destroyed.connect(self._disconnect_theme)
        if parent is not None:
            parent.installEventFilter(self)
        self.setFixedSize(self.sizeHint())
        self._update_cursor()
        self.hide()

    # ------------------------------------------------------------------
    # 场景
    # ------------------------------------------------------------------
    def sizeHint(self):
        if self._collapsed:
            return QSize(self.EXPAND_BUTTON_SIZE, self.EXPAND_BUTTON_SIZE)
        return QSize(
            self.IMAGE_SIZE + 2 * self.PADDING,
            self.IMAGE_SIZE + 2 * self.PADDING,
        )

    @property
    def direction(self) -> np.ndarray:
        """从观察中心指向相机的单位向量（副本）。"""

        return self._direction.copy()

    @property
    def view_up(self) -> np.ndarray:
        """画面的向上方向（副本，与 direction 正交）。"""

        return self._view_up.copy()

    @property
    def zoom(self) -> float:
        """滚轮推拉出来的缩放：1 为取景时的原始大小，越大越近。"""

        return float(self._zoom)

    @property
    def _pose(self):
        return pose_from_vectors(self._direction, (0.0, 0.0, 0.0), self._view_up)

    @property
    def azimuth(self) -> float:
        """按「视角」面板的口径读出的方位角（度）。"""

        return float(self._pose.azimuth)

    @property
    def elevation(self) -> float:
        """按「视角」面板的口径读出的仰角（度，[-90, 90]）。"""

        return float(self._pose.elevation)

    @property
    def roll(self) -> float:
        """按「视角」面板的口径读出的滚转角（度）。"""

        return float(self._pose.roll)

    def camera_state(self) -> dict:
        """宿主据此与数据体包围盒合成相机。"""

        return {
            "direction": tuple(float(value) for value in self._direction),
            "view_up": tuple(float(value) for value in self._view_up),
            "zoom": float(self._zoom),
        }

    def apply_flip(self, desired: bool) -> bool:
        """宿主的「图像翻转」开关变化时调用：相机绕到对侧并把 up 向量取反。

        只换观察点，数据、坐标与切片范围标记都不动。返回是否真的翻转了。
        """

        desired = bool(desired)
        if desired == self._flip_applied:
            return False
        self._direction = -self._direction
        self._view_up = -self._view_up
        self._flip_applied = desired
        return True

    def set_scene(self, *, axis, space, interval, frame, projection, image=None):
        """绑定当前页面的场景；image 为 None 时只画线框立方体与标记。"""

        self._axis = int(axis)
        self._space = space
        self._interval = interval
        self._frame = frame
        self._projection = projection
        self._image = image
        self._active = True
        self.update()

    def clear_scene(self):
        self._active = False
        self._image = None
        self._projection = None
        self._frame = None
        self._space = None
        self._interval = None
        self._axis = None
        self._end_drag()
        self._wheel_timer.stop()
        # 这里只是隐藏场景，页没变：收起状态原样保留（切到别的视图再切回来仍是收起）。
        # 换页 / 关页 / 渲染面换主由 bind_page 恢复展开（不发信号，宿主会重新同步）。
        if self._collapsed:
            self._hover = None
        self._update_cursor()
        self.hide()

    @property
    def page_key(self) -> str:
        """收起状态所属的页面标识（空串 = 还没绑定 / 已解绑）。"""

        return self._page_key

    def bind_page(self, page_key):
        """绑定页面标识：页变了就恢复展开——收起状态只属于当前页。

        同一页重新绑定（切到别的视图再切回来）保持收起；换页、关页、渲染面换主时
        传入新页 id 或 ``None`` 即恢复展开。不发信号：宿主随后会重新同步。
        """

        key = "" if page_key is None else str(page_key)
        if key == self._page_key:
            return
        self._page_key = key
        self._manual_size = False
        if self._collapsed:
            self._collapsed = False
            self._hover = None
            self.setFixedSize(self.sizeHint())
            self._update_cursor()
            self.update()

    @property
    def scene_ready(self) -> bool:
        return bool(
            self._active
            and self._frame is not None
            and self._projection is not None
            and self._space is not None
            and self._interval is not None
        )

    @property
    def axis(self):
        return self._axis

    @property
    def collapsed(self) -> bool:
        """小图是否已收起（只剩左上角的展开按钮）。"""

        return bool(self._collapsed)

    def set_collapsed(self, collapsed: bool):
        """收起 / 展开。收起时只留左上角的展开按钮，相机状态原样保留。"""

        self._manual_size = True
        self._apply_collapsed(bool(collapsed))

    def _apply_collapsed(self, collapsed: bool):
        if collapsed == self._collapsed:
            return
        self._collapsed = collapsed
        self._end_drag()
        self._wheel_timer.stop()
        self._wheel_delta = 0
        self._hover = None
        self.setFixedSize(self.sizeHint())
        self._update_cursor()
        self.reposition()
        self.update()
        self.collapsedChanged.emit(collapsed)

    def show_collapsed(self):
        """宿主在收起状态下重新同步时调用：只让展开按钮保持可见，不取数不渲染。"""

        self._active = True
        self.reposition()
        self.update()

    def refresh(self):
        """只重绘（标记跟随同一份 AxisInterval），不重渲染小图。"""

        self.update()

    def reposition(self):
        parent = self.parentWidget()
        if parent is None or not self._active:
            return
        if not self._manual_size:
            # During layout the parent may briefly be smaller than the panel.
            # Wait for usable geometry instead of latching that transient size.
            extent = self.IMAGE_SIZE + 2 * self.PADDING
            w, h = parent.width() - 2 * self.MARGIN, parent.height() - 2 * self.MARGIN
            if min(w, h) < extent:
                self.hide()
                return
            compact = w * h < 4 * extent ** 2
            if compact != self._collapsed:
                self._apply_collapsed(compact)
                return
        if (parent.width() < self.width() + 2 * self.MARGIN
                or parent.height() < self.height() + 2 * self.MARGIN):
            # 画布太小：宁可不给标记，也不要盖住整幅图。
            self.hide()
            return
        self.move(self.MARGIN, self.MARGIN)
        self.show()
        self.raise_()

    def eventFilter(self, watched, event):
        if watched is self.parentWidget() and event.type() == QEvent.Resize:
            self.reposition()
        return super().eventFilter(watched, event)

    # ------------------------------------------------------------------
    # 坐标换算
    # ------------------------------------------------------------------
    def _to_widget(self, pixels) -> np.ndarray:
        """投影像素（渲染时的设备像素）换算到小图绘制矩形的逻辑坐标。"""

        values = np.asarray(pixels, dtype=np.float64).reshape(-1, 2)
        width = max(float(self._projection.size[0]), 1.0)
        height = max(float(self._projection.size[1]), 1.0)
        out = np.empty_like(values)
        out[:, 0] = self.PADDING + values[:, 0] * (self.IMAGE_SIZE / width)
        out[:, 1] = self.PADDING + values[:, 1] * (self.IMAGE_SIZE / height)
        return out

    def _slab_range(self):
        """标记在法向轴上的两端（全局下标，已夹到渲染范围内）。"""

        axis = self._axis
        origin = float(self._frame.origin_index[axis])
        extent = float(self._frame.extent_index[axis])
        low, up = self._interval.to_indices(self._space.coords)
        low = min(max(float(low), origin), extent)
        up = min(max(float(up), origin), extent)
        return (low, up) if low <= up else (up, low)

    def _display_point(self, position):
        """控件坐标换算到小图渲染窗口的 VTK 显示坐标（原点在左下角、y 向上）。

        与 QVTKRenderWindowInteractor 的换算一致：``(x, height - y - 1)``。
        """

        return (
            float(position.x()) - self.PADDING,
            self.IMAGE_SIZE - (float(position.y()) - self.PADDING) - 1.0,
        )

    def _display_center(self):
        return (self.IMAGE_SIZE / 2.0, self.IMAGE_SIZE / 2.0)

    def _view_direction(self) -> np.ndarray:
        """视线方向（指向远离相机的一侧）：平行投影矩阵两行的叉积。"""

        matrix = np.asarray(self._projection.matrix, dtype=np.float64).reshape(2, 4)
        return np.cross(matrix[0, :3], matrix[1, :3])

    def _collapse_button_rect(self) -> QRectF:
        """展开状态下右下角折叠按钮的命中区。"""

        size = self.COLLAPSE_BUTTON_SIZE
        inset = self.COLLAPSE_BUTTON_INSET
        return QRectF(
            self.width() - size - inset, self.height() - size - inset, size, size
        )

    def toggle_button_at(self, position) -> bool:
        """按下位置（控件坐标）是否落在收起 / 展开按钮上。

        只看几何、不看场景是否就绪：宿主在未聚焦视图上补点时，聚焦那一下会先把
        场景清掉、等下一次渲染再同步。控件自己的按下（``mousePressEvent``）另外
        还要求场景在场。
        """

        if self._collapsed:
            # 收起后整个控件就是左上角的展开按钮。
            return QRectF(self.rect()).contains(QPointF(position))
        return self._collapse_button_rect().contains(QPointF(position))

    def toggle_collapsed_at(self, position) -> bool:
        """位置在收起 / 展开按钮上就切换一次；返回是否切换了。"""

        if not self.toggle_button_at(position):
            return False
        self.set_collapsed(not self._collapsed)
        return True

    # ------------------------------------------------------------------
    # 交互：折叠按钮、左键旋转、Ctrl+左键滚转、滚轮推拉
    # ------------------------------------------------------------------
    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            return
        if self._collapsed:
            # 收起后整个控件就是展开按钮；场景不在（控件已隐藏）时按了不生效。
            if self._active:
                self.toggle_collapsed_at(event.pos())
            event.accept()
            return
        if not self.scene_ready:
            return
        if self.toggle_collapsed_at(event.pos()):
            event.accept()
            return
        modifiers = event.modifiers()
        if modifiers & Qt.ShiftModifier:
            # 主 3D 视图里 Shift+左键（以及 Shift+Ctrl+左键）是平移 / 推拉拖动，
            # 小图不提供这些手势：按住 Shift 的左键拖动什么都不做。
            event.accept()
            return
        # 手势在按下时确定：按住 Ctrl 是滚转，否则是旋转（与 VTK 轨迹球一致）。
        self._drag_mode = "roll" if modifiers & Qt.ControlModifier else "rotate"
        self._drag_last = QPointF(event.pos())
        self._update_cursor()
        event.accept()

    def mouseMoveEvent(self, event):
        if self._drag_last is None:
            self._update_hover(QPointF(event.pos()))
            return
        position = QPointF(event.pos())
        previous = self._drag_last
        self._drag_last = position
        if self._drag_mode == "roll":
            angle = trackball_roll_angle(
                self._display_point(previous), self._display_point(position),
                self._display_center(),
            )
            if angle == 0.0:
                event.accept()
                return
            self._direction, self._view_up = trackball_roll(
                self._direction, self._view_up, angle
            )
        else:
            dx = position.x() - previous.x()
            dy = -(position.y() - previous.y())  # Qt 的 y 向下，VTK 显示坐标向上
            azimuth, elevation = trackball_drag_angles(
                dx, dy, (self.IMAGE_SIZE, self.IMAGE_SIZE)
            )
            if azimuth == 0.0 and elevation == 0.0:
                event.accept()
                return
            self._direction, self._view_up = trackball_rotate(
                self._direction, self._view_up, azimuth, elevation
            )
        self.cameraChanged.emit()
        event.accept()

    def mouseReleaseEvent(self, event):
        if self._drag_last is None or event.button() != Qt.LeftButton:
            return
        self._end_drag()
        self._update_hover(QPointF(event.pos()))
        self.cameraCommitted.emit()
        event.accept()

    def wheelEvent(self, event):
        if self._collapsed or not self.scene_ready:
            event.accept()
            return
        # 与 QVTK 一致：累计到 120 才走一步，余量清零。
        self._wheel_delta += int(event.angleDelta().y())
        forward = None
        if self._wheel_delta >= WHEEL_STEP_DELTA:
            forward = True
            self._wheel_delta = 0
        elif self._wheel_delta <= -WHEEL_STEP_DELTA:
            forward = False
            self._wheel_delta = 0
        if forward is not None:
            zoom = trackball_zoom(self._zoom, forward=forward)
            if zoom != self._zoom:
                self._zoom = zoom
                self.cameraChanged.emit()
                self._wheel_timer.start()
        event.accept()

    def _end_drag(self):
        self._drag_mode = None
        self._drag_last = None

    def _update_hover(self, position):
        if self._collapsed:
            target = "expand"
        elif self.scene_ready and self._collapse_button_rect().contains(position):
            target = "collapse"
        else:
            target = None
        if target == self._hover:
            return
        self._hover = target
        self._update_cursor()
        self.update()

    def _update_cursor(self):
        if self._hover == "collapse":
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip("收起缩略图")
        elif self._hover == "expand":
            self.setCursor(Qt.PointingHandCursor)
            self.setToolTip("展开缩略图")
        else:
            self.setCursor(
                Qt.ClosedHandCursor if self._drag_last is not None else Qt.OpenHandCursor
            )
            self.setToolTip("")

    def leaveEvent(self, event):
        if self._hover is not None:
            self._hover = None
            self._update_cursor()
            self.update()
        super().leaveEvent(event)

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        self._paint_panel(painter)
        if self._collapsed:
            # 展开按钮在左上角：箭头指向右下角，表示面板从角落向外展开。
            self._paint_corner_glyph(
                painter, QRectF(self.rect()), towards="bottom_right",
                hovered=self._hover == "expand",
            )
            return
        if not self.scene_ready:
            return
        image_rect = QRectF(self.PADDING, self.PADDING, self.IMAGE_SIZE, self.IMAGE_SIZE)
        # 滚轮放大后数据体与标记都会超出小图：裁到小图矩形内，不盖住面板边框。
        painter.save()
        painter.setClipRect(image_rect)
        if self._image is not None and not self._image.isNull():
            painter.drawImage(image_rect, self._image)
        else:
            self._paint_wireframe(painter)
        self._paint_domain_frame(painter)
        self._paint_slab(painter)
        painter.restore()
        self._paint_collapse_button(painter)

    def _paint_panel(self, painter):
        panel = QPainterPath()
        panel.addRoundedRect(QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5), 7, 7)
        background = QColor(theme.BG_2)
        background.setAlpha(232)
        border = QColor(theme.TEXT_2 if self._hover == "expand" else theme.BORDER_HEX)
        painter.setPen(QPen(border, 1))
        painter.setBrush(background)
        painter.drawPath(panel)

    def _paint_collapse_button(self, painter):
        """右下角的折叠图标：半透明底 + 指向左上角的对角箭头（缩回角落）。"""

        rect = self._collapse_button_rect()
        hovered = self._hover == "collapse"
        background = QColor(theme.BG_4 if hovered else theme.BG_3)
        background.setAlpha(236 if hovered else 208)
        border = QColor(theme.TEXT_2 if hovered else theme.BORDER_HEX)
        painter.setPen(QPen(border, 1))
        painter.setBrush(background)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 5, 5)
        self._paint_corner_glyph(painter, rect, towards="top_left", hovered=hovered)

    @staticmethod
    def _corner_glyph_points(rect, towards):
        """对角箭头的 (尾, 尖, 两个倒钩)；``towards`` 指箭头指向矩形的哪个角。"""

        margin = rect.width() * 0.30
        barb = rect.width() * 0.26
        if towards == "top_left":
            tail = QPointF(rect.right() - margin, rect.bottom() - margin)
            tip = QPointF(rect.left() + margin, rect.top() + margin)
            barbs = (QPointF(tip.x() + barb, tip.y()), QPointF(tip.x(), tip.y() + barb))
        else:
            tail = QPointF(rect.left() + margin, rect.top() + margin)
            tip = QPointF(rect.right() - margin, rect.bottom() - margin)
            barbs = (QPointF(tip.x() - barb, tip.y()), QPointF(tip.x(), tip.y() - barb))
        return tail, tip, barbs

    def _paint_corner_glyph(self, painter, rect, *, towards, hovered):
        """对角箭头。收起：指向左上角（缩回角落）；展开：指向右下角（从角落展开）。"""

        pen = QPen(QColor(theme.TEXT_1 if hovered else theme.TEXT_2), 1.6)
        pen.setCapStyle(Qt.RoundCap)
        pen.setJoinStyle(Qt.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.NoBrush)
        tail, tip, barbs = self._corner_glyph_points(rect, towards)
        painter.drawLine(tail, tip)
        for point in barbs:
            painter.drawLine(tip, point)

    #: 盒子十二条棱在八个角（box_corners / domain_corners）里的下标对。
    _BOX_EDGES = (
        (0, 1), (2, 3), (4, 5), (6, 7),
        (0, 2), (1, 3), (4, 6), (5, 7),
        (0, 4), (1, 5), (2, 6), (3, 7),
    )

    def _draw_box_edges(self, painter, corners):
        for first, second in self._BOX_EDGES:
            painter.drawLine(
                QPointF(float(corners[first][0]), float(corners[first][1])),
                QPointF(float(corners[second][0]), float(corners[second][1])),
            )

    def _paint_wireframe(self, painter):
        corners = self._to_widget(self._projection.project(self._frame.box_corners()))
        painter.setPen(QPen(QColor(theme.TEXT_3), 1))
        painter.setBrush(Qt.NoBrush)
        self._draw_box_edges(painter, corners)

    def _paint_domain_frame(self, painter):
        """裁剪 / ROI 页：画出完整数据域的参考框（与父页 3D 视图的坐标轴盒同范围）。"""

        frame = self._frame
        if frame is None or not getattr(frame, "is_cropped", False):
            return
        corners = self._to_widget(self._projection.project(frame.domain_corners()))
        color = QColor(theme.TEXT_3)
        color.setAlpha(110)
        painter.setPen(QPen(color, 1))
        painter.setBrush(Qt.NoBrush)
        self._draw_box_edges(painter, corners)

    def _ordered_faces(self):
        """标记两端面按离相机的远近排好：返回 (far, near)，元素是控件坐标里的 QPointF。

        相机可以翻到任意一侧，所以先后不能写死：投影矩阵两行的叉积就是视线方向
        （指向远离相机的一侧），沿它算深度即可。
        """

        axis = self._axis
        low, up = self._slab_range()
        world = self._frame.slab_corners(axis, low, up)
        corners = self._to_widget(self._projection.project(world))
        low_face = [QPointF(float(x), float(y)) for x, y in corners[:4]]
        up_face = [QPointF(float(x), float(y)) for x, y in corners[4:]]
        depth = world @ self._view_direction()
        if float(depth[:4].mean()) >= float(depth[4:].mean()):
            return low_face, up_face
        return up_face, low_face

    def _paint_slab(self, painter):
        """把当前切片范围画成一整块：两端面 + 四条侧棱；单层时退化成一个面。"""

        _axis = self._axis
        low, up = self._slab_range()
        accent = QColor(theme.ACCENT)
        fill = QColor(accent)
        fill.setAlpha(46)
        stroke = QColor(accent)
        stroke.setAlpha(225)
        painter.setBrush(fill)
        painter.setPen(QPen(stroke, 1.6))
        far, near = self._ordered_faces()
        if abs(up - low) <= 1e-9:
            painter.drawPolygon(QPolygonF(near))
            return
        painter.drawPolygon(QPolygonF(far))
        painter.drawPolygon(QPolygonF(near))
        for index in range(4):
            painter.drawLine(near[index], far[index])

    # ------------------------------------------------------------------
    # 主题
    # ------------------------------------------------------------------
    def _on_theme_changed(self, _name=None):
        if not sip.isdeleted(self):
            self.update()

    def _disconnect_theme(self, *_args):
        try:
            theme.changed.disconnect(self._theme_listener)
        except (TypeError, RuntimeError, AttributeError):
            pass


__all__ = ["SliceLocatorWidget"]
