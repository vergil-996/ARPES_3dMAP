# -*- coding: utf-8 -*-
"""Draggable floating popups and coordinate bubble for 2D slice calibration."""
from __future__ import annotations

from typing import Optional

from PyQt5 import sip
from PyQt5.QtCore import QEvent, QPoint, QRect, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QGuiApplication, QPainter, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from bandscope.ui import theme
from bandscope.ui.floating_layer import is_layer_event, layer_blocked, raise_overlay
from bandscope.ui.vector_icons import (
    grip_dots_icon,
    set_button_vector_icon,
)


def _style_icon_button(btn: QToolButton, *, primary: bool = False) -> None:
    if primary:
        btn.setStyleSheet(
            f"QToolButton {{ background: {theme.ACCENT_SOFT}; border: 1px solid {theme.ACCENT}; border-radius: 5px; }}"
            f"QToolButton:hover {{ background: {theme.BG_4}; border-color: {theme.ACCENT_HOVER}; }}"
            f"QToolButton:pressed {{ background: {theme.ACCENT_SOFT}; }}"
            f"QToolButton:disabled {{ background: transparent; border-color: {theme.BORDER_HEX}; }}"
        )
    else:
        btn.setStyleSheet(
            f"QToolButton {{ background: transparent; border: 1px solid {theme.BORDER_HEX}; border-radius: 5px; }}"
            f"QToolButton:hover {{ background: {theme.BG_4}; }}"
            f"QToolButton:disabled {{ border-color: {theme.BORDER_HEX}; }}"
        )


def _icon_button(
    parent: QWidget,
    *,
    object_name: str,
    accessible_name: str,
    tooltip: str,
    icon_name: str,
    color_role: str = "TEXT_2",
    size: int = 26,
    icon_px: int = 16,
    primary: bool = False,
) -> QToolButton:
    btn = QToolButton(parent)
    btn.setObjectName(object_name)
    btn.setAutoRaise(True)
    btn.setCursor(Qt.PointingHandCursor)
    btn.setFixedSize(size, size)
    btn.setToolButtonStyle(Qt.ToolButtonIconOnly)
    btn.setAccessibleName(accessible_name)
    btn.setToolTip(tooltip)
    set_button_vector_icon(btn, icon_name, icon_px, color_role=color_role)
    _style_icon_button(btn, primary=primary)
    return btn


class _GripHandle(QLabel):
    """Six-dot drag handle moving its owning floating popup."""

    def __init__(self, popup: "_DraggableCalibrationPopup") -> None:
        super().__init__(popup)
        self._popup = popup
        self._drag_offset: Optional[QPoint] = None
        self.setFixedSize(16, 22)
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("拖动浮框")
        self.setAccessibleName("拖动浮框")
        self.setAlignment(Qt.AlignCenter)
        self.refresh_icon()

    def refresh_icon(self) -> None:
        self.setPixmap(grip_dots_icon(theme.TEXT_3).pixmap(14, 14))

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._drag_offset = event.globalPos() - self._popup.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and (event.buttons() & Qt.LeftButton):
            target = event.globalPos() - self._drag_offset
            self._popup.move_by_user(target)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_offset is not None:
            self._drag_offset = None
            event.accept()
            return
        super().mouseReleaseEvent(event)


class _DraggableCalibrationPopup(QFrame):
    """Translucent rounded floating tool popup with grip handle and bubble avoidance."""

    CORNER_RADIUS = 8

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._user_pos: Optional[QPoint] = None
        self._view_rect: Optional[QRect] = None
        self._header_drag_offset: Optional[QPoint] = None
        self._filter_installed = False
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
            self._filter_installed = True

        self._root = QVBoxLayout(self)
        self._root.setContentsMargins(10, 8, 10, 8)
        self._root.setSpacing(6)

        self.row = QHBoxLayout()
        self.row.setContentsMargins(0, 0, 0, 0)
        self.row.setSpacing(6)
        self.grip = _GripHandle(self)
        self.row.addWidget(self.grip, 0, Qt.AlignVCenter)
        self._root.addLayout(self.row)

        self.error_label = QLabel(self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {theme.DANGER}; font-size: 11px;")
        self.error_label.hide()
        self._root.addWidget(self.error_label)
        self._theme_connected = True
        theme.changed.connect(self._on_theme_changed)

    def _on_theme_changed(self, _name: str = "") -> None:
        if not sip.isdeleted(self):
            self.apply_theme()

    def apply_theme(self) -> None:
        self.grip.refresh_icon()
        self.error_label.setStyleSheet(f"color: {theme.DANGER}; font-size: 11px;")
        self.update()

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 1.0))
        bg = QColor(theme.BG_2)
        bg.setAlpha(245)
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, self.CORNER_RADIUS, self.CORNER_RADIUS)

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and not isinstance(self.childAt(event.pos()), QLineEdit):
            self._header_drag_offset = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._header_drag_offset is not None and (event.buttons() & Qt.LeftButton):
            self.move_by_user(event.globalPos() - self._header_drag_offset)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._header_drag_offset is not None:
            self._header_drag_offset = None
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def set_error(self, message: str = "") -> None:
        text = str(message or "").strip()
        if text:
            self.error_label.setText(text)
            self.error_label.show()
        else:
            self.error_label.clear()
            self.error_label.hide()
        self.adjustSize()

    def _clamp_to_bounds(self, pos: QPoint) -> QPoint:
        self.adjustSize()
        size = self.sizeHint()
        x, y = pos.x(), pos.y()
        bounds = self._view_rect
        if bounds is None or not bounds.isValid():
            screen = QGuiApplication.screenAt(pos) or QGuiApplication.primaryScreen()
            if screen is not None:
                bounds = screen.availableGeometry()
        if bounds is not None and bounds.isValid():
            margin = 6
            min_x = bounds.left() + margin
            min_y = bounds.top() + margin
            max_x = max(min_x, bounds.right() - size.width() - margin)
            max_y = max(min_y, bounds.bottom() - size.height() - margin)
            x = max(min_x, min(x, max_x))
            y = max(min_y, min(y, max_y))
        return QPoint(int(x), int(y))

    def move_by_user(self, pos: QPoint) -> None:
        clamped = self._clamp_to_bounds(pos)
        self._user_pos = QPoint(clamped)
        self.move(clamped)

    def place_in_view(self, view_rect: Optional[QRect], default_pos: QPoint, *, avoid: Optional[QRect] = None) -> None:
        self._view_rect = QRect(view_rect) if view_rect is not None and view_rect.isValid() else None
        base = QPoint(self._user_pos) if self._user_pos is not None else QPoint(default_pos)
        target = self._clamp_to_bounds(base)
        if avoid is not None and avoid.isValid():
            popup_rect = QRect(target, self.sizeHint())
            if popup_rect.intersects(avoid.adjusted(-8, -8, 8, 8)):
                # Prefer nudging below, then above, then left of the active bubble.
                candidates = [
                    QPoint(target.x(), avoid.bottom() + 10),
                    QPoint(target.x(), avoid.top() - popup_rect.height() - 10),
                    QPoint(avoid.left() - popup_rect.width() - 10, target.y()),
                    QPoint(avoid.right() + 10, target.y()),
                ]
                for cand in candidates:
                    clamped = self._clamp_to_bounds(cand)
                    if not QRect(clamped, self.sizeHint()).intersects(avoid.adjusted(-4, -4, 4, 4)):
                        target = clamped
                        break
        self.move(target)

    def avoid_bubble(self, bubble_rect: Optional[QRect]) -> None:
        if not self.isVisible() or bubble_rect is None or not bubble_rect.isValid():
            return
        self.place_in_view(self._view_rect, self.pos(), avoid=bubble_rect)

    def reset_user_position(self) -> None:
        self._user_pos = None

    def _host_window(self) -> Optional[QWidget]:
        parent = self.parentWidget()
        return parent.window() if parent is not None else None

    def show_overlay(self) -> None:
        host = self._host_window()
        if host is not None and layer_blocked(host):
            return
        self.adjustSize()
        self.show()
        raise_overlay(self, host)

    def eventFilter(self, obj, event):
        try:
            if not self.isVisible() or not is_layer_event(obj, event):
                return False
            host = self._host_window()
            if event.type() == QEvent.WindowDeactivate and host is not None and layer_blocked(host):
                self.hide()
        except RuntimeError:
            return False
        return False

    def cleanup(self) -> None:
        if getattr(self, "_theme_connected", False):
            try:
                theme.changed.disconnect(self._on_theme_changed)
            except Exception:
                pass
            self._theme_connected = False
        if self._filter_installed:
            app = QApplication.instance()
            if app is not None:
                try:
                    app.removeEventFilter(self)
                except Exception:
                    pass
            self._filter_installed = False
        self.hide()
        self.deleteLater()


class SliceSpacingPopup(_DraggableCalibrationPopup):
    """Distance/spacing floating popup with editable value, editable unit, and icon actions."""

    confirm_requested = pyqtSignal()
    reset_requested = pyqtSignal()
    axis_toggle_requested = pyqtSignal()
    distance_edited = pyqtSignal(str)
    unit_edited = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("slice_calibration_spacing_popup")
        self.setAccessibleName("间距定标浮框")

        self.axis_toggle_button = _icon_button(
            self,
            object_name="slice_calibration_axis_toggle",
            accessible_name="切换定标轴",
            tooltip="切换定标轴",
            icon_name="axis_toggle_v",
            color_role="TEXT_2",
            size=28,
            icon_px=18,
        )
        self.axis_toggle_button.clicked.connect(self.axis_toggle_requested)
        self.axis_toggle_button.hide()
        self.row.addWidget(self.axis_toggle_button, 0, Qt.AlignVCenter)

        self.distance_edit = QLineEdit(self)
        self.distance_edit.setObjectName("slice_calibration_distance_edit")
        self.distance_edit.setAccessibleName("目标间距")
        self.distance_edit.setToolTip("目标间距")
        self.distance_edit.setFixedSize(86, 28)
        self.distance_edit.setStyleSheet(theme.value_input_qss())
        self.distance_edit.textEdited.connect(self.distance_edited)
        self.distance_edit.returnPressed.connect(self.confirm_requested)
        self.row.addWidget(self.distance_edit, 0, Qt.AlignVCenter)

        self.unit_edit = QLineEdit(self)
        self.unit_edit.setObjectName("slice_calibration_unit_edit")
        self.unit_edit.setAccessibleName("目标单位")
        self.unit_edit.setToolTip("目标单位")
        self.unit_edit.setFixedSize(56, 28)
        self.unit_edit.setStyleSheet(theme.value_input_qss())
        self.unit_edit.textEdited.connect(self.unit_edited)
        self.unit_edit.returnPressed.connect(self.confirm_requested)
        self.row.addWidget(self.unit_edit, 0, Qt.AlignVCenter)

        self.confirm_button = _icon_button(
            self,
            object_name="slice_calibration_spacing_confirm",
            accessible_name="确定间距",
            tooltip="确定间距",
            icon_name="check",
            color_role="ACCENT",
            primary=True,
        )
        self.confirm_button.clicked.connect(self.confirm_requested)
        self.row.addWidget(self.confirm_button, 0, Qt.AlignVCenter)

        self.reset_button = _icon_button(
            self,
            object_name="slice_calibration_spacing_reset",
            accessible_name="重置间距",
            tooltip="重置间距",
            icon_name="reset_arc",
            color_role="TEXT_2",
        )
        self.reset_button.clicked.connect(self.reset_requested)
        self.row.addWidget(self.reset_button, 0, Qt.AlignVCenter)

    def set_axis_toggle(
        self,
        *,
        visible: bool,
        axis: str = "v",
        enabled: bool = True,
        tooltip: str = "切换定标轴",
    ) -> None:
        self.axis_toggle_button.setVisible(bool(visible))
        if visible:
            icon_name = "axis_toggle_h" if axis == "h" else "axis_toggle_v"
            set_button_vector_icon(self.axis_toggle_button, icon_name, 18, color_role="TEXT_2")
            self.axis_toggle_button.setEnabled(bool(enabled))
            self.axis_toggle_button.setToolTip(str(tooltip or "切换定标轴"))
            self.axis_toggle_button.setAccessibleName(str(tooltip or "切换定标轴"))
        self.adjustSize()

    def set_values(self, distance_text: str, unit_text: str) -> None:
        self.distance_edit.blockSignals(True)
        self.distance_edit.setText(str(distance_text))
        self.distance_edit.blockSignals(False)
        self.unit_edit.blockSignals(True)
        self.unit_edit.setText(str(unit_text))
        self.unit_edit.blockSignals(False)

    def apply_theme(self) -> None:
        super().apply_theme()
        self.distance_edit.setStyleSheet(theme.value_input_qss())
        self.unit_edit.setStyleSheet(theme.value_input_qss())
        _style_icon_button(self.axis_toggle_button, primary=False)
        _style_icon_button(self.confirm_button, primary=True)
        _style_icon_button(self.reset_button, primary=False)
        set_button_vector_icon(
            self.axis_toggle_button,
            str(self.axis_toggle_button.property("vectorIconName") or "axis_toggle_v"),
            18,
            color_role="TEXT_2",
        )
        set_button_vector_icon(self.confirm_button, "check", 16, color_role="ACCENT")
        set_button_vector_icon(self.reset_button, "reset_arc", 16, color_role="TEXT_2")
        self.update()


class SliceZeroPopup(_DraggableCalibrationPopup):
    """Zero-point floating popup with two-way coordinate inputs and icon actions."""

    confirm_requested = pyqtSignal()
    reset_requested = pyqtSignal()
    primary_edited = pyqtSignal(str)
    secondary_edited = pyqtSignal(str)

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("slice_calibration_zero_popup")
        self.setAccessibleName("零点定标浮框")

        self.primary_label = QLabel("kx", self)
        self.primary_label.setStyleSheet(theme.field_label_qss())
        self.row.addWidget(self.primary_label, 0, Qt.AlignVCenter)

        self.primary_edit = QLineEdit(self)
        self.primary_edit.setObjectName("slice_calibration_zero_primary_edit")
        self.primary_edit.setAccessibleName("零点坐标")
        self.primary_edit.setFixedSize(80, 28)
        self.primary_edit.setStyleSheet(theme.value_input_qss())
        self.primary_edit.textEdited.connect(self.primary_edited)
        self.primary_edit.returnPressed.connect(self.confirm_requested)
        self.row.addWidget(self.primary_edit, 0, Qt.AlignVCenter)

        self.secondary_label = QLabel("ky", self)
        self.secondary_label.setStyleSheet(theme.field_label_qss())
        self.row.addWidget(self.secondary_label, 0, Qt.AlignVCenter)

        self.secondary_edit = QLineEdit(self)
        self.secondary_edit.setObjectName("slice_calibration_zero_secondary_edit")
        self.secondary_edit.setAccessibleName("零点纵坐标")
        self.secondary_edit.setFixedSize(80, 28)
        self.secondary_edit.setStyleSheet(theme.value_input_qss())
        self.secondary_edit.textEdited.connect(self.secondary_edited)
        self.secondary_edit.returnPressed.connect(self.confirm_requested)
        self.row.addWidget(self.secondary_edit, 0, Qt.AlignVCenter)

        self.confirm_button = _icon_button(
            self,
            object_name="slice_calibration_zero_confirm",
            accessible_name="确定零点",
            tooltip="确定零点",
            icon_name="check",
            color_role="ACCENT",
            primary=True,
        )
        self.confirm_button.clicked.connect(self.confirm_requested)
        self.row.addWidget(self.confirm_button, 0, Qt.AlignVCenter)

        self.reset_button = _icon_button(
            self,
            object_name="slice_calibration_zero_reset",
            accessible_name="重置零点",
            tooltip="重置零点",
            icon_name="reset_arc",
            color_role="TEXT_2",
        )
        self.reset_button.clicked.connect(self.reset_requested)
        self.row.addWidget(self.reset_button, 0, Qt.AlignVCenter)

    def configure_fields(
        self,
        *,
        primary_label: str,
        primary_value: str,
        secondary_visible: bool,
        secondary_label: str = "",
        secondary_value: str = "",
    ) -> None:
        self.primary_label.setText(str(primary_label))
        self.primary_edit.setAccessibleName(f"零点 {primary_label}")
        self.primary_edit.setToolTip(f"零点 {primary_label}")
        self.primary_edit.blockSignals(True)
        self.primary_edit.setText(str(primary_value))
        self.primary_edit.blockSignals(False)

        self.secondary_label.setVisible(bool(secondary_visible))
        self.secondary_edit.setVisible(bool(secondary_visible))
        if secondary_visible:
            self.secondary_label.setText(str(secondary_label))
            self.secondary_edit.setAccessibleName(f"零点 {secondary_label}")
            self.secondary_edit.setToolTip(f"零点 {secondary_label}")
            self.secondary_edit.blockSignals(True)
            self.secondary_edit.setText(str(secondary_value))
            self.secondary_edit.blockSignals(False)
        self.adjustSize()

    def apply_theme(self) -> None:
        super().apply_theme()
        self.primary_label.setStyleSheet(theme.field_label_qss())
        self.secondary_label.setStyleSheet(theme.field_label_qss())
        self.primary_edit.setStyleSheet(theme.value_input_qss())
        self.secondary_edit.setStyleSheet(theme.value_input_qss())
        _style_icon_button(self.confirm_button, primary=True)
        _style_icon_button(self.reset_button, primary=False)
        set_button_vector_icon(self.confirm_button, "check", 16, color_role="ACCENT")
        set_button_vector_icon(self.reset_button, "reset_arc", 16, color_role="TEXT_2")
        self.update()


class CoordinateBubble(QFrame):
    """Mouse-transparent floating coordinate bubble visible throughout drags."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setObjectName("slice_calibration_coord_bubble")
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setAttribute(Qt.WA_TransparentForMouseEvents, True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 5, 8, 5)
        self.label = QLabel(self)
        self.label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 11px;")
        layout.addWidget(self.label)

    def paintEvent(self, _event) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 1.0))
        bg = QColor(theme.BG_3)
        bg.setAlpha(242)
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 6.0, 6.0)

    def show_text_at(self, text: str, global_pos: QPoint, *, view_rect: Optional[QRect] = None) -> QRect:
        self.label.setStyleSheet(f"color: {theme.TEXT_1}; font-size: 11px;")
        self.label.setText(str(text))
        self.adjustSize()
        size = self.sizeHint()
        x = global_pos.x() + 14
        y = global_pos.y() - size.height() - 12
        bounds = view_rect
        if bounds is None or not bounds.isValid():
            screen = QGuiApplication.screenAt(global_pos) or QGuiApplication.primaryScreen()
            if screen is not None:
                bounds = screen.availableGeometry()
        if bounds is not None and bounds.isValid():
            if x + size.width() > bounds.right() - 4:
                x = global_pos.x() - size.width() - 14
            if y < bounds.top() + 4:
                y = global_pos.y() + 16
            x = max(bounds.left() + 4, min(x, bounds.right() - size.width() - 4))
            y = max(bounds.top() + 4, min(y, bounds.bottom() - size.height() - 4))
        self.move(int(x), int(y))
        if not self.isVisible():
            self.show()
        parent = self.parentWidget()
        raise_overlay(self, parent.window() if parent is not None else None)
        return QRect(self.pos(), size)


__all__ = [
    "CoordinateBubble",
    "SliceSpacingPopup",
    "SliceZeroPopup",
]
