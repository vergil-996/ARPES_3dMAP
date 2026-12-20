import math

from PyQt5.QtCore import QPoint, QPointF, QRectF, Qt, QSignalBlocker, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtWidgets import (
    QAbstractSpinBox,
    QApplication,
    QFrame,
    QLabel,
    QVBoxLayout,
    QWidget,
)

from bandscope.ui import theme
from bandscope.ui.ui_controls import ActionButton, RotationSpinBox


class RotationDial(QWidget):
    angle_changed = pyqtSignal(float)
    drag_finished = pyqtSignal(float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._angle = 0.0
        self._dragging = False
        self._drag_angle = 0.0
        self._last_pointer_angle = 0.0
        self.value_editor = None
        self.setFixedSize(172, 172)
        self.setCursor(Qt.PointingHandCursor)
        self.setAccessibleName("Kx–Ky 平面旋转圆盘")
        self.setToolTip("拖动外圈旋转；跨越顶部时角度连续变化")

    def angle(self):
        return float(self._angle)

    def set_angle(self, angle):
        self._angle = self._clamp(angle)
        self.update()

    def set_value_editor(self, editor):
        self.value_editor = editor
        self._center_value_editor()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._center_value_editor()

    def _center_value_editor(self):
        if self.value_editor is None:
            return
        center = self.rect().center()
        editor = self.value_editor
        editor.move(center.x() - editor.width() // 2, center.y() - editor.height() // 2)

    @staticmethod
    def _clamp(angle):
        return max(-360.0, min(360.0, round(float(angle), 2)))

    def _ring_geometry(self):
        rect = QRectF(self.rect()).adjusted(12, 12, -12, -12)
        return rect, rect.center(), rect.width() / 2.0

    def _pointer_angle(self, position):
        _rect, center, _radius = self._ring_geometry()
        delta = position - center
        return math.degrees(math.atan2(delta.x(), -delta.y()))

    def _inside_outer_ring(self, position):
        _rect, center, radius = self._ring_geometry()
        distance = math.hypot(position.x() - center.x(), position.y() - center.y())
        return radius * 0.64 <= distance <= radius * 1.12

    def mousePressEvent(self, event):
        position = QPointF(event.localPos())
        if event.button() != Qt.LeftButton or not self._inside_outer_ring(position):
            super().mousePressEvent(event)
            return
        self._dragging = True
        self._drag_angle = self._angle
        self._last_pointer_angle = self._pointer_angle(position)
        self.setCursor(Qt.ClosedHandCursor)
        event.accept()

    def mouseMoveEvent(self, event):
        if not self._dragging:
            super().mouseMoveEvent(event)
            return
        pointer_angle = self._pointer_angle(QPointF(event.localPos()))
        delta = (pointer_angle - self._last_pointer_angle + 180.0) % 360.0 - 180.0
        self._last_pointer_angle = pointer_angle
        next_angle = max(-360.0, min(360.0, self._drag_angle + delta))
        self._drag_angle = next_angle
        displayed = self._clamp(next_angle)
        if displayed != self._angle:
            self.set_angle(displayed)
            self.angle_changed.emit(displayed)
        event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.LeftButton or not self._dragging:
            super().mouseReleaseEvent(event)
            return
        self._dragging = False
        self.setCursor(Qt.PointingHandCursor)
        self.drag_finished.emit(self._angle)
        event.accept()

    def cancel_drag(self):
        self._dragging = False
        self._drag_angle = self._angle
        self.releaseMouse()
        self.setCursor(Qt.PointingHandCursor)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect, center, radius = self._ring_geometry()

        painter.setBrush(Qt.NoBrush)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 7.0, Qt.SolidLine, Qt.RoundCap))
        painter.drawEllipse(rect)
        painter.setPen(QPen(QColor(theme.BG_4), 3.0, Qt.SolidLine, Qt.RoundCap))
        painter.drawEllipse(rect)

        painter.setPen(QPen(QColor(theme.TEXT_3), 1.0))
        for degrees in range(0, 360, 15):
            radians = math.radians(degrees)
            direction = QPointF(math.sin(radians), -math.cos(radians))
            outer = center + direction * (radius + 7.0)
            inner = center + direction * (radius + (3.0 if degrees % 90 else 1.0))
            painter.drawLine(inner, outer)

        if abs(self._angle) >= 0.005:
            painter.setPen(QPen(QColor(theme.ACCENT), 3.0, Qt.SolidLine, Qt.RoundCap))
            painter.drawArc(rect, 90 * 16, -round(self._angle * 16))

        radians = math.radians(self._angle)
        direction = QPointF(math.sin(radians), -math.cos(radians))
        handle = center + direction * radius
        painter.setPen(QPen(QColor(theme.BG_2), 2.0))
        painter.setBrush(QColor(theme.ACCENT if self._dragging or abs(self._angle) >= 0.005 else theme.TEXT_2))
        painter.drawEllipse(handle, 6.0, 6.0)
        painter.setPen(QPen(QColor(theme.TEXT_2), 1.5, Qt.SolidLine, Qt.RoundCap))
        painter.drawLine(center + direction * (radius - 13.0), center + direction * (radius - 7.0))


class RotationDialPanel(QFrame):
    rotation_preview = pyqtSignal(float)
    rotation_committed = pyqtSignal(float)
    angle_presented = pyqtSignal(float)
    closed = pyqtSignal()
    reset_position_requested = pyqtSignal()

    #: 面板圆角半径。
    CORNER_RADIUS = 8

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setObjectName("rotation_dial_panel")
        # 顶层透明浮窗：圆角背景由 paintEvent 抗锯齿绘制，四角不留原生方角杂点。
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._editor_dirty = False
        self._suppress_commit = False
        self._dismissing = False
        self._drag_offset = None
        self._view_key = None
        self._user_positions = {}

        layout = QVBoxLayout(self)
        layout.setContentsMargins(14, 10, 14, 12)
        layout.setSpacing(8)

        self.drag_handle = QFrame(self)
        self.drag_handle.setObjectName("rotation_dial_drag_handle")
        self.drag_handle.setFixedSize(28, 4)
        self.drag_handle.setCursor(Qt.SizeAllCursor)
        self.drag_handle.setToolTip("按住拖动旋转面板；双击复位")
        self.drag_handle.setAttribute(Qt.WA_StyledBackground, True)
        layout.addWidget(self.drag_handle, 0, Qt.AlignHCenter)

        self.title_label = QLabel("Kx–Ky 平面旋转 / °", self)
        self.title_label.setAlignment(Qt.AlignCenter)
        self.title_label.setCursor(Qt.SizeAllCursor)
        self.title_label.setToolTip("按住拖动旋转面板；双击复位")
        layout.addWidget(self.title_label)

        self.dial = RotationDial(self)
        self.edit_rotation = RotationSpinBox(self.dial)
        self.edit_rotation.setAccessibleName("Z 轴旋转角度")
        self.edit_rotation.setRange(-360.0, 360.0)
        self.edit_rotation.setDecimals(2)
        self.edit_rotation.setSingleStep(1.0)
        self.edit_rotation.setButtonSymbols(QAbstractSpinBox.NoButtons)
        self.edit_rotation.setAlignment(Qt.AlignCenter)
        self.edit_rotation.setFixedSize(88, 30)
        self.edit_rotation.setToolTip("输入 −360° 到 +360°；上下键每次调整 1°；回车提交")
        self.edit_rotation.setValue(0.0)
        self.dial.set_value_editor(self.edit_rotation)
        layout.addWidget(self.dial, 0, Qt.AlignCenter)

        self.zero_button = ActionButton(self)
        self.zero_button.setText("归零")
        self.zero_button.setAccessibleName("旋转角度归零")
        self.zero_button.setFixedHeight(28)
        self.zero_button.setToolTip("立即恢复 0°，保持相机位置和朝向")
        theme.style_push_button(self.zero_button, "quiet")
        layout.addWidget(self.zero_button)

        self.dial.angle_changed.connect(self._on_dial_angle)
        self.dial.drag_finished.connect(self._on_drag_finished)
        self.edit_rotation.textChanged.connect(self._on_editor_text_changed)
        self.edit_rotation.editingFinished.connect(self._on_editing_finished)
        self.zero_button.clicked.connect(self.zero_angle)
        self.apply_theme()
        self.adjustSize()

    def apply_theme(self):
        theme.set_stylesheet_if_changed(
            self.drag_handle,
            "QFrame#rotation_dial_drag_handle {"
            f" background-color: {theme.BORDER_STRONG};"
            " border: none; border-radius: 2px; }"
            "QFrame#rotation_dial_drag_handle:hover {"
            f" background-color: {theme._qss_color('TEXT_3')}; }}",
        )
        theme.set_stylesheet_if_changed(self.title_label, theme.field_label_qss())
        self.update()

    @property
    def is_dismissing(self):
        return bool(self._dismissing)

    def set_view_key(self, view_key):
        self._view_key = view_key

    def remembered_position(self, view_key=None):
        key = self._view_key if view_key is None else view_key
        pos = self._user_positions.get(key)
        return QPoint(pos) if pos is not None else None

    def forget_view_position(self, view_key):
        self._user_positions.pop(view_key, None)

    def forget_positions(self):
        self._user_positions.clear()

    def _clamp_position(self, point):
        point = QPoint(point)
        screen = QApplication.screenAt(point) or QApplication.primaryScreen()
        if screen is None:
            return point
        area = screen.availableGeometry()
        max_x = max(area.left(), area.right() - self.width() + 1)
        max_y = max(area.top(), area.bottom() - self.height() + 1)
        return QPoint(
            max(area.left(), min(point.x(), max_x)),
            max(area.top(), min(point.y(), max_y)),
        )

    def _default_position(self, anchor_widget):
        if anchor_widget is not None:
            anchor = anchor_widget.mapToGlobal(QPoint(0, 0))
            x = anchor.x() - self.width() - 8
            y = anchor.y() - self.height() // 2 + anchor_widget.height() // 2
            return self._clamp_position(QPoint(x, y))
        screen = QApplication.primaryScreen()
        if screen is not None:
            area = screen.availableGeometry()
            center = area.center()
            return self._clamp_position(
                QPoint(center.x() - self.width() // 2, center.y() - self.height() // 2)
            )
        return QPoint(8, 8)

    def show_near(self, anchor_widget=None, *, view_key=None):
        """优先恢复该视图拖动记住的位置，否则在旋转按钮左侧打开。"""
        self.adjustSize()
        self._view_key = view_key
        remembered = self._user_positions.get(view_key)
        if remembered is not None:
            self.move(self._clamp_position(remembered))
        else:
            self.move(self._default_position(anchor_widget))
        self.show()
        self.raise_()

    def reset_position_near(self, anchor_widget=None):
        self._user_positions.pop(self._view_key, None)
        self.adjustSize()
        self.move(self._default_position(anchor_widget))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._drag_offset is None:
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None:
            self.move(self._clamp_position(event.globalPos() - self._drag_offset))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_offset is not None and event.button() == Qt.LeftButton:
            self._drag_offset = None
            self._user_positions[self._view_key] = QPoint(self.pos())
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_offset = None
            self._user_positions.pop(self._view_key, None)
            self.reset_position_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 1))
        painter.setBrush(QColor(theme.BG_2))
        painter.drawRoundedRect(rect, self.CORNER_RADIUS, self.CORNER_RADIUS)

    def current_angle(self):
        try:
            angle = float(self.edit_rotation.text().strip())
        except (TypeError, ValueError):
            angle = float(self.edit_rotation.value())
        return max(-360.0, min(360.0, angle))

    def set_angle(self, angle):
        value = max(-360.0, min(360.0, round(float(angle), 2)))
        blocker = QSignalBlocker(self.edit_rotation)
        self.edit_rotation.setValue(value)
        del blocker
        self.dial.set_angle(value)
        self._editor_dirty = False
        self.angle_presented.emit(value)

    def _on_dial_angle(self, angle):
        self.set_angle(angle)
        self.rotation_preview.emit(self.current_angle())

    def _on_drag_finished(self, angle):
        self.set_angle(angle)
        self.rotation_committed.emit(self.current_angle())

    def _on_editor_text_changed(self, text):
        try:
            angle = float(str(text).strip())
        except (TypeError, ValueError):
            return
        if not -360.0 <= angle <= 360.0:
            return
        self._editor_dirty = True
        self.dial.set_angle(angle)
        self.angle_presented.emit(angle)
        self.rotation_preview.emit(angle)

    def _on_editing_finished(self):
        if self._suppress_commit:
            return
        self.commit_editor()

    def commit_editor(self):
        value = self.current_angle()
        self.set_angle(value)
        self.rotation_committed.emit(self.current_angle())

    def finish_editing(self):
        if self._editor_dirty:
            self.commit_editor()
        else:
            self.edit_rotation.clearFocus()

    def zero_angle(self):
        self.set_angle(0.0)
        self.rotation_committed.emit(0.0)

    def dismiss(self):
        self.dial.cancel_drag()
        self._drag_offset = None
        self._editor_dirty = False
        self._suppress_commit = True
        self._dismissing = True
        try:
            self.hide()
        finally:
            self._suppress_commit = False
            self._dismissing = False

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.close()
            event.accept()
            return
        super().keyPressEvent(event)

    def showEvent(self, event):
        super().showEvent(event)
        self.dial._center_value_editor()
        self.edit_rotation.setFocus(Qt.ActiveWindowFocusReason)
        self.edit_rotation.selectAll()

    def hideEvent(self, event):
        self._drag_offset = None
        self.dial.cancel_drag()
        if self._editor_dirty and not self._suppress_commit:
            self.commit_editor()
        super().hideEvent(event)
        self.closed.emit()
