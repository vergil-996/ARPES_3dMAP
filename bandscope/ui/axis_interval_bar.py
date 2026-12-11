"""Canvas footer control for a physical, two-ended axis interval."""

from __future__ import annotations

from PyQt5.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPointF,
    QRectF,
    QSize,
    Qt,
    QPropertyAnimation,
    QTimer,
    pyqtProperty,
    pyqtSignal,
)
from PyQt5.QtGui import QColor, QCursor, QPainter, QPainterPath, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QDoubleSpinBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QToolButton,
    QWidget,
)

from bandscope.ui import theme
from bandscope.ui.floating_layer import layer_blocked
from bandscope.ui.groove_painting import paint_groove
from bandscope.ui.relief_painting import paint_raised_path


class EndpointSpinBox(QDoubleSpinBox):
    cancelled = pyqtSignal()

    def focusInEvent(self, event):
        self._value_before_edit = self.value()
        super().focusInEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.setValue(getattr(self, "_value_before_edit", self.value()))
            self.cancelled.emit()
            event.accept()
            return
        super().keyPressEvent(event)


class CoordinatePopup(QFrame):
    submitted = pyqtSignal(float)
    cancelled = pyqtSignal()

    #: 离开滑条 / 浮窗后多久收起（毫秒）：要够把光标从手柄移进浮窗。
    HIDE_DELAY_MS = 400
    #: 光标离浮窗多近算「正在移向它」（像素）：盖住滑条与浮窗之间的空档。
    BRIDGE = 24

    def __init__(self, parent=None):
        # 挂在滑条名下（被宿主拥有）：Windows 上被拥有的窗口永远压在宿主之上，
        # 浮窗不会在用户把光标移向它的途中被宿主或别的窗口盖住。
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setObjectName("axis_coordinate_popup")
        self.setStyleSheet(
            f"QFrame#axis_coordinate_popup {{ background: {theme.BG_3};"
            f"border: 1px solid {theme.BORDER_HEX}; border-radius: 7px; }}"
        )
        layout = QHBoxLayout(self)
        layout.setContentsMargins(8, 6, 8, 6)
        layout.setSpacing(6)
        self.endpoint_marker = QLabel(self)
        self.endpoint_marker.setFixedSize(7, 7)
        layout.addWidget(self.endpoint_marker, 0, Qt.AlignVCenter)
        self.value_edit = EndpointSpinBox(self)
        self.value_edit.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.value_edit.setKeyboardTracking(False)
        self.value_edit.setAlignment(Qt.AlignCenter)
        self.value_edit.setFixedSize(112, 28)
        self.value_edit.setStyleSheet(theme.value_input_qss())
        layout.addWidget(self.value_edit)
        self.value_edit.editingFinished.connect(self._submit)
        self.value_edit.cancelled.connect(self._cancel)
        #: 用户真的在用浮窗（点进去 / 敲了键）：到点也不能自己收起。
        self._interacting = False
        for watched in (self, self.value_edit, self.value_edit.lineEdit()):
            if watched is not None:
                watched.installEventFilter(self)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(self.HIDE_DELAY_MS)
        self._hide_timer.timeout.connect(self._hide_if_idle)

    def present(self, slider, endpoint, global_center):
        space = slider._space
        interval = slider._interval
        if space is None or interval is None:
            return
        self._interacting = False
        center = endpoint == "center"
        value = interval.center if center else (
            interval.low if endpoint == "low" else interval.up
        )
        unit = "" if space.describes_index else space.unit
        minimum, maximum = space.minimum, space.maximum
        if center:
            # 整体平移保持长度，可编辑范围收窄到中心实际可达的区间。
            half = interval.length / 2.0
            minimum, maximum = minimum + half, maximum - half
            if minimum > maximum:
                minimum = maximum
        self.value_edit.blockSignals(True)
        self.value_edit.setDecimals(space.decimals)
        self.value_edit.setRange(minimum, maximum)
        self.value_edit.setSingleStep(space.step)
        self.value_edit.setSuffix(f" {unit}" if unit else "")
        self.value_edit.setValue(value)
        self.value_edit.blockSignals(False)
        if center:
            # 与 _draw_center_handle 一致：标记按主题取反色。
            light = theme.current_theme() == "light"
            color = (theme.RANGE_HANDLE_LIGHT_FILL if light
                     else theme.RANGE_HANDLE_DARK_FILL)
            border = (theme.RANGE_HANDLE_DARK_FILL if light
                      else theme.RANGE_HANDLE_LIGHT_FILL)
        else:
            color = (theme.RANGE_HANDLE_DARK_FILL if endpoint == "low"
                     else theme.RANGE_HANDLE_LIGHT_FILL)
            border = (theme.RANGE_HANDLE_DARK_BORDER if endpoint == "low"
                      else theme.RANGE_HANDLE_LIGHT_BORDER)
        self.endpoint_marker.setStyleSheet(
            f"background: {color}; border: 1px solid {border}; border-radius: 3px;"
        )
        role = "中心" if center else ("下限" if endpoint == "low" else "上限")
        self.value_edit.setAccessibleName(f"{space.display_label} {role}")
        self.adjustSize()
        self.reposition(global_center)
        self._hide_timer.stop()
        if layer_blocked(slider.window()):
            # 别的顶层窗口在前：坐标浮窗不能压在它上面。
            self.hide()
            return
        self.show()
        self.raise_()

    def reposition(self, global_center):
        """按锚点挪位置；不碰输入框里的内容（用户可能正在输入）。"""
        anchor = QPoint(global_center) - QPoint(self.width() // 2, self.height() + 12)
        screen = QApplication.screenAt(global_center) or QApplication.primaryScreen()
        if screen is not None:
            available = screen.availableGeometry()
            anchor.setX(min(max(anchor.x(), available.left() + 4),
                            available.right() - self.width() - 4))
            if anchor.y() < available.top() + 4:
                anchor.setY(global_center.y() + 24)
        self.move(anchor)

    def schedule_hide(self):
        self._hide_timer.start()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.MouseButtonPress, QEvent.KeyPress):
            # 用户真的在用浮窗（点进去 / 敲了键）。
            self._interacting = True
        return super().eventFilter(watched, event)

    def hideEvent(self, event):
        self._interacting = False
        super().hideEvent(event)

    def _hide_if_idle(self):
        """到点才收起：光标还在浮窗里（或正移向它）、或用户正在输入时不能收。

        浮窗在用户眼皮底下消失的话，下一次点击就落到下面的视图上。被留着时下一拍
        再问一次，光标停在浮窗边上不会无限期留着。
        """
        if self._holds_the_popup():
            self._hide_timer.start()
            return
        self.hide()

    def _holds_the_popup(self) -> bool:
        """用户正在用浮窗，或光标在浮窗里 / 紧挨着它。"""
        if self._interacting or self.underMouse():
            return True
        bridge = self.BRIDGE
        return self.geometry().adjusted(-bridge, -bridge, bridge, bridge).contains(
            self._cursor_pos()
        )

    @staticmethod
    def _cursor_pos():
        """当前光标的全局位置；测试可换成固定答案。"""
        return QCursor.pos()

    def enterEvent(self, event):
        self._hide_timer.stop()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.schedule_hide()
        super().leaveEvent(event)

    def _submit(self):
        if not self.isVisible():
            return
        value = float(self.value_edit.value())
        self.hide()
        self.submitted.emit(value)

    def _cancel(self):
        self.hide()
        self.cancelled.emit()


class LockBadge(QToolButton):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._open_progress = 0.0
        self.setFixedSize(24, 16)
        self.setStyleSheet("QToolButton { min-width: 0; min-height: 0; padding: 0; }")
        self.setCursor(Qt.PointingHandCursor)
        self.setToolTip("解锁区间；随后向左拖黑端、向右拖白端")
        self.setAccessibleName("解锁切片区间")
        self._animation = QPropertyAnimation(self, b"openProgress", self)
        self._animation.setDuration(180)
        self._animation.setEasingCurve(QEasingCurve.OutCubic)
        self._animation.finished.connect(self._after_unlock)

    def _get_open_progress(self):
        return self._open_progress

    def _set_open_progress(self, value):
        self._open_progress = float(value)
        self.update()

    openProgress = pyqtProperty(float, _get_open_progress, _set_open_progress)

    def show_locked(self):
        self._animation.stop()
        self._open_progress = 0.0
        self.show()
        self.update()

    def animate_unlock(self):
        self._animation.stop()
        self._animation.setStartValue(self._open_progress)
        self._animation.setEndValue(1.0)
        self._animation.start()

    def _after_unlock(self):
        if self._open_progress >= 1.0:
            self.hide()
            self._open_progress = 0.0

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        background = QPainterPath()
        background.addRoundedRect(QRectF(self.rect()).adjusted(1.0, 0.5, -1.0, -1.0), 6, 6)
        paint_raised_path(
            painter, background, theme.BG_3,
            theme.TEXT_3 if self.underMouse() else theme.BORDER_HEX,
            pressed=self.isDown(),
        )

        lift = 3.0 * self._open_progress
        shackle = QPainterPath()
        shackle.moveTo(9.0, 7.0)
        shackle.lineTo(9.0, 4.5 - lift)
        shackle.cubicTo(9.0, 0.5 - lift, 15.0, 0.5 - lift, 15.0, 4.5 - lift)
        if self._open_progress < 0.55:
            shackle.lineTo(15.0, 7.0)
        for color, offset in (
            (QColor(0, 0, 0, 80), 0.55),
            (QColor(255, 255, 255, 95), -0.45),
            (QColor(theme.TEXT_1), 0.0),
        ):
            painter.save()
            painter.translate(0.0, offset)
            painter.setPen(QPen(color, 1.5, Qt.SolidLine, Qt.RoundCap, Qt.RoundJoin))
            painter.setBrush(Qt.NoBrush)
            painter.drawPath(shackle)
            painter.restore()

        body = QPainterPath()
        body.addRoundedRect(QRectF(7.0, 7.0, 10.0, 6.5), 2, 2)
        paint_raised_path(
            painter, body, theme.TEXT_1, theme.TEXT_1,
            pressed=self.isDown(), shadow=False,
        )
        painter.setBrush(QColor(theme.BG_3))
        painter.setPen(Qt.NoPen)
        painter.drawEllipse(QPointF(12.0, 10.0), 0.8, 0.8)


class DualRangeSlider(QWidget):
    endpointPreview = pyqtSignal(str, float)
    endpointCommitted = pyqtSignal(str, float)
    centerPreview = pyqtSignal(float)
    centerCommitted = pyqtSignal(float)
    interactionFinished = pyqtSignal()
    lockRequested = pyqtSignal(bool)

    TRACK_Y = 30
    HANDLE_WIDTH = 10
    HANDLE_HEIGHT = 16
    HANDLE_HIT_PADDING = 2
    CENTER_HANDLE_Y = 49
    CENTER_HANDLE_RADIUS = 4
    CENTER_HANDLE_HIT_PADDING = 3
    SIDE_MARGIN = 10

    def __init__(self, parent=None):
        super().__init__(parent)
        self._space = None
        self._interval = None
        self._drag_mode = None
        self._drag_origin = 0.0
        self._drag_center = 0.0
        self._hovered = None
        self._badge_locked = False
        self.setMinimumSize(170, 60)
        self.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Fixed)
        self.setMouseTracking(True)
        self.setCursor(Qt.ArrowCursor)
        self.setToolTip("拖动黑白端点调整区间；拖动中点下方圆点整体平移；悬停端点或圆点可编辑坐标")
        self.lock_badge = LockBadge(self)
        self.lock_badge.clicked.connect(lambda: self.lockRequested.emit(False))
        self.lock_badge.hide()
        self.coordinate_popup = CoordinatePopup(self)
        self.coordinate_popup.submitted.connect(self._commit_popup)
        self._popup_endpoint = "low"

    def sync(self, space, interval, enabled=True):
        was_locked = self._badge_locked
        self._space = space
        self._interval = interval
        self._badge_locked = bool(interval is not None and interval.locked)
        self.setEnabled(bool(enabled))
        if interval is not None and interval.locked:
            self.lock_badge.show_locked()
        elif was_locked:
            self.lock_badge.animate_unlock()
        else:
            self.lock_badge.hide()
        self._position_lock_badge()
        self.update()

    def _track_left(self):
        return self.SIDE_MARGIN + self.HANDLE_WIDTH / 2

    def _track_right(self):
        return max(self._track_left(), self.width() - self.SIDE_MARGIN - self.HANDLE_WIDTH / 2)

    def _x_for(self, value):
        if self._space is None or self._space.physical_span <= 0:
            return self._track_left()
        ratio = (float(value) - self._space.minimum) / self._space.physical_span
        ratio = min(max(ratio, 0.0), 1.0)
        return self._track_left() + ratio * (self._track_right() - self._track_left())

    def _value_for(self, x):
        if self._space is None:
            return 0.0
        width = max(self._track_right() - self._track_left(), 1.0)
        ratio = min(max((x - self._track_left()) / width, 0.0), 1.0)
        return self._space.minimum + ratio * self._space.physical_span

    def handle_center(self, endpoint):
        if self._interval is None:
            return 0.0
        return self._x_for(self._interval.low if endpoint == "low" else self._interval.up)

    def center_handle_center(self):
        x = (self.handle_center("low") + self.handle_center("up")) / 2.0
        return QPointF(x, self.CENTER_HANDLE_Y)

    def _has_center_handle(self):
        return self._interval is not None and self._interval.length > 0.0

    def _handle_rect(self, x, collapsed=False):
        outline = 4 if collapsed else 0
        return QRectF(
            x - (self.HANDLE_WIDTH + outline) / 2,
            self.TRACK_Y - (self.HANDLE_HEIGHT + outline) / 2,
            self.HANDLE_WIDTH + outline,
            self.HANDLE_HEIGHT + outline,
        )

    def _endpoint_at(self, position):
        if self._interval is None:
            return None
        point = QPointF(position)
        low_x = self.handle_center("low")
        up_x = self.handle_center("up")
        collapsed = self._interval.locked and self._interval.length == 0.0
        if abs(low_x - up_x) < 1.0:
            hit_rect = self._handle_rect(low_x, collapsed).adjusted(
                -self.HANDLE_HIT_PADDING, -self.HANDLE_HIT_PADDING,
                self.HANDLE_HIT_PADDING, self.HANDLE_HIT_PADDING,
            )
            if not hit_rect.contains(point):
                return None
            return "low" if point.x() < low_x else "up"
        candidates = []
        for endpoint, x in (("low", low_x), ("up", up_x)):
            hit_rect = self._handle_rect(x).adjusted(
                -self.HANDLE_HIT_PADDING, -self.HANDLE_HIT_PADDING,
                self.HANDLE_HIT_PADDING, self.HANDLE_HIT_PADDING,
            )
            if hit_rect.contains(point):
                candidates.append((abs(point.x() - x), endpoint))
        if not candidates:
            return None
        return min(candidates)[1]

    def _center_handle_at(self, position):
        if not self._has_center_handle():
            return False
        center = self.center_handle_center()
        radius = self.CENTER_HANDLE_RADIUS + self.CENTER_HANDLE_HIT_PADDING
        hit_rect = QRectF(center.x() - radius, center.y() - radius, radius * 2, radius * 2)
        return hit_rect.contains(QPointF(position))

    def _target_at(self, position):
        if self._center_handle_at(position):
            return "center"
        return self._endpoint_at(position)

    def mousePressEvent(self, event):
        if not self.isEnabled() or self._interval is None or event.button() != Qt.LeftButton:
            return
        target = self._target_at(event.pos())
        if target is None:
            return
        # 浮框目标在按下时确定并在整个拖动中保持，避免中途从下限跳成中心。
        if target == "center":
            self._drag_mode = "center"
            self._popup_endpoint = "center"
            self._show_popup("center")
        elif self._interval.locked:
            self._drag_mode = "center"
            self._popup_endpoint = "low"
            self._show_popup("low")
        else:
            self._drag_mode = target
            self._popup_endpoint = target
            self._show_popup(target)
        self._drag_origin = self._value_for(event.pos().x())
        self._drag_center = self._interval.center
        event.accept()

    def mouseMoveEvent(self, event):
        if self._interval is None:
            return
        if self._drag_mode is not None:
            value = self._value_for(event.pos().x())
            if self._drag_mode == "center":
                self.centerPreview.emit(self._drag_center + value - self._drag_origin)
                # 整体平移时浮框要跟着手柄走：按下时确定的目标（圆点是中心，
                # 合拢合并手柄与锁定端点是下限）每次按模型重锚，而不是跟光标。
                if self._popup_endpoint == "center" or self._interval.locked:
                    self._show_popup(self._popup_endpoint)
            else:
                self.endpointPreview.emit(self._drag_mode, value)
                self._show_popup(self._drag_mode)
            event.accept()
            return
        target = self._target_at(event.pos())
        if target != self._hovered:
            self._hovered = target
            self.setCursor(Qt.PointingHandCursor if target is not None else Qt.ArrowCursor)
            if target in ("low", "up"):
                self._popup_endpoint = "low" if self._interval.locked else target
                self._show_popup(self._popup_endpoint)
            elif target == "center":
                self._popup_endpoint = "center"
                self._show_popup("center")
            else:
                self.coordinate_popup.schedule_hide()
        self.update()

    def mouseReleaseEvent(self, event):
        if self._drag_mode is None or event.button() != Qt.LeftButton:
            return
        self._drag_mode = None
        self.interactionFinished.emit()
        event.accept()

    def leaveEvent(self, event):
        self._hovered = None
        self.setCursor(Qt.ArrowCursor)
        if self._drag_mode is None:
            self.coordinate_popup.schedule_hide()
        super().leaveEvent(event)

    def changeEvent(self, event):
        if event.type() == QEvent.EnabledChange and not self.isEnabled():
            # 浮窗挂在滑条名下：滑条禁用时它也跟着禁用，禁用窗口不接收点击——
            # 留着只会让点击穿到下面的视图上。
            self.coordinate_popup.hide()
        super().changeEvent(event)

    def hideEvent(self, event):
        self.coordinate_popup.hide()
        super().hideEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._position_lock_badge()
        popup = self.coordinate_popup
        if popup.isVisible() and self._interval is not None:
            # 布局变了：浮窗跟着手柄挪位置，不在用户眼皮底下消失。
            popup.reposition(self._popup_anchor(self._popup_endpoint))

    def _position_lock_badge(self):
        if self._interval is None:
            return
        x = int(self.handle_center("low") - self.lock_badge.width() / 2)
        self.lock_badge.move(min(max(x, 0), max(self.width() - self.lock_badge.width(), 0)), 0)

    def _show_popup(self, endpoint):
        if self._space is None or self._interval is None:
            return
        if endpoint == "center" and not self._has_center_handle():
            # 圆点只在区间分离时存在；合拢后没有可编辑的中心。
            self.coordinate_popup.schedule_hide()
            return
        self._popup_endpoint = endpoint
        self.coordinate_popup.present(self, endpoint, self._popup_anchor(endpoint))

    def _popup_anchor(self, endpoint):
        """浮窗锚点：目标手柄正上方（全局坐标）。"""
        if endpoint == "center":
            x = self.center_handle_center().x()
        else:
            x = self.handle_center("low" if self._interval.locked else endpoint)
        return self.mapToGlobal(QPoint(int(x), 4))

    def _commit_popup(self, value):
        if self._popup_endpoint == "center":
            self.centerCommitted.emit(float(value))
            return
        self.endpointCommitted.emit(self._popup_endpoint, float(value))

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        left = self._track_left()
        right = self._track_right()
        track = QRectF(left, self.TRACK_Y - 2.5, right - left, 5.0)
        selected = None
        if self._interval is not None:
            low_x = self.handle_center("low")
            up_x = self.handle_center("up")
            selected = QRectF(low_x, self.TRACK_Y - 2.5, max(up_x - low_x, 0.0), 5.0)

        def paint_selected(painter, _rect):
            if selected is not None and selected.width() > 0:
                painter.setPen(Qt.NoPen)
                painter.setBrush(theme.token_color("ACCENT_DIM"))
                painter.drawRoundedRect(selected, 2.5, 2.5)

        paint_groove(
            painter, track, content=paint_selected if selected is not None else None,
        )
        if self._interval is None:
            return

        collapsed = self._interval.locked and self._interval.length == 0.0
        if collapsed:
            self._draw_handle(painter, low_x, "up", collapsed=True)
            self._draw_handle(painter, low_x, "low")
        else:
            self._draw_handle(painter, low_x, "low")
            self._draw_handle(painter, up_x, "up")
        if self._has_center_handle():
            self._draw_center_handle(painter)
        self._position_lock_badge()

    def _draw_center_handle(self, painter):
        center = self.center_handle_center()
        stem_pen = QPen(QColor(theme.TEXT_3), 1, Qt.DashLine, Qt.RoundCap)
        painter.setPen(stem_pen)
        painter.setBrush(Qt.NoBrush)
        painter.drawLine(
            QPointF(center.x(), self.TRACK_Y + 4),
            QPointF(center.x(), center.y() - self.CENTER_HANDLE_RADIUS),
        )
        active = self._hovered == "center" or self._drag_mode == "center"
        light = theme.current_theme() == "light"
        fill = theme.RANGE_HANDLE_LIGHT_FILL if light else theme.RANGE_HANDLE_DARK_FILL
        border = theme.RANGE_HANDLE_DARK_FILL if light else theme.RANGE_HANDLE_LIGHT_FILL
        handle = QPainterPath()
        handle.addEllipse(center, self.CENTER_HANDLE_RADIUS, self.CENTER_HANDLE_RADIUS)
        paint_raised_path(
            painter, handle, fill, theme.TEXT_1 if active else border,
            pressed=self._drag_mode == "center",
        )

    def _draw_handle(self, painter, x, endpoint, collapsed=False):
        outer = self._handle_rect(x, collapsed)
        white = endpoint == "up"
        fill = QColor(theme.RANGE_HANDLE_LIGHT_FILL if white
                      else theme.RANGE_HANDLE_DARK_FILL)
        border = QColor(theme.RANGE_HANDLE_LIGHT_BORDER if white
                        else theme.RANGE_HANDLE_DARK_BORDER)
        if self._hovered == endpoint or self._drag_mode == endpoint:
            border = QColor(theme.TEXT_1)
        handle = QPainterPath()
        radius = outer.width() / 2
        handle.addRoundedRect(outer, radius, radius)
        paint_raised_path(
            painter, handle, fill, border,
            pressed=self._drag_mode == endpoint,
        )


class AxisIntervalControl(QWidget):
    endpointPreview = pyqtSignal(str, float)
    endpointCommitted = pyqtSignal(str, float)
    centerPreview = pyqtSignal(float)
    centerCommitted = pyqtSignal(float)
    interactionFinished = pyqtSignal()
    lockRequested = pyqtSignal(bool)

    def __init__(self, parent=None):
        super().__init__(parent)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.accent = QFrame(self)
        self.accent.setFixedSize(3, 30)
        self.accent.setStyleSheet(
            f"background: {theme.ACCENT}; border: none; border-radius: 1px;"
        )
        layout.addWidget(self.accent, 0, Qt.AlignVCenter)

        self.title_label = QLabel("二维切片", self)
        self.title_label.setStyleSheet(theme.card_title_qss())
        layout.addWidget(self.title_label, 0, Qt.AlignVCenter)

        self.range_slider = DualRangeSlider(self)
        layout.addWidget(self.range_slider, 1)
        self.range_slider.endpointPreview.connect(self.endpointPreview)
        self.range_slider.endpointCommitted.connect(self.endpointCommitted)
        self.range_slider.centerPreview.connect(self.centerPreview)
        self.range_slider.centerCommitted.connect(self.centerCommitted)
        self.range_slider.interactionFinished.connect(self.interactionFinished)
        self.range_slider.lockRequested.connect(self.lockRequested)

        self.input_length = QDoubleSpinBox(self)
        self.input_length.setFixedSize(112, 29)
        self.input_length.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.input_length.setKeyboardTracking(False)
        self.input_length.setAlignment(Qt.AlignCenter)
        self.input_length.setStyleSheet(theme.value_input_qss())
        self.input_length.setToolTip("区间长度 = 上限 − 下限；以中心扩缩，输入 0 合拢锁定")
        layout.addWidget(self.input_length, 0, Qt.AlignVCenter)

    def sync(self, space, interval, enabled=True):
        if space is None or interval is None:
            return
        if space.key == "delay":
            self.title_label.setText("时间延迟" if space.label == "时间" else space.label)
            self.input_length.setAccessibleName("积分长度")
        else:
            plane = {"X": "YZ", "Y": "XZ", "E": "XY"}.get(space.key, "二维")
            self.title_label.setText(f"{plane} 切片")
            self.input_length.setAccessibleName("区间长度")
        unit = "" if space.describes_index else space.unit
        self.input_length.setSuffix(f" {unit}" if unit else "")
        self.range_slider.sync(space, interval, enabled)

    def minimumSizeHint(self):
        return QSize(370, 60)


__all__ = ["AxisIntervalControl", "DualRangeSlider"]
