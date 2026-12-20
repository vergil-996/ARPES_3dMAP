# -*- coding: utf-8 -*-
"""通用无边框坐标范围浮窗（供裁剪、框选与局部增强等交互盒复用）。

共享纯库组件：只依赖 PyQt5 与 `bandscope.ui` 通用样式/浮层辅助，不导入任何插件。
"""
from __future__ import annotations

from typing import Optional, Sequence

from PyQt5.QtCore import QEvent, QPoint, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.core.crop_model import axis_labels
from bandscope.ui.floating_layer import (
    defer,
    is_layer_event,
    is_layer_window,
    layer_blocked,
    raise_overlay,
)
from bandscope.ui.numeric_wheel import enable_numeric_wheel

#: 浮窗与工具条 / 视图边缘之间留的间距。
POPUP_MARGIN = 8


class FloatingBoundsPopup(QFrame):
    """无边框常驻浮窗：标题行 + 可选扩展行 + 六个数值输入 + 错误提示 + 子类自填的操作行。

    用 Qt.Tool 而不是 Qt.Popup：窗口由工具或画布交互打开，是常驻浮窗——不抢鼠标、
    不因点击别处消失，可以一边拖选区一边改范围。位置按视图键记忆：默认落在活动
    视图内部、工具条左侧，用户拖动过的视图沿用它自己记住的位置。
    """

    edited = pyqtSignal()

    #: 标题行右端的拖动提示：整行可拖动，无边框窗口靠它表明自己是浮窗。
    DRAG_HINT_TEXT = "按住拖动"
    #: 浮窗圆角半径。
    CORNER_RADIUS = 8
    #: 浮窗固定宽度。
    WIDTH = 360

    def __init__(self, parent=None):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setFixedWidth(self.WIDTH)
        # 顶层透明浮窗：圆角背景由 paintEvent 抗锯齿绘制，四角不留原生方角杂点。
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setCursor(Qt.ArrowCursor)
        self._drag_offset = None
        #: 视图键 -> 用户拖到的位置（按视图记忆，不跨视图串位）。
        self._user_positions = {}
        self._view_key = None
        #: 用户或宿主想让它显示：有别的顶层窗口在前时先收起，宿主回到前台再原样显示。
        self._desired_visible = False
        app = QApplication.instance()
        self._filter_installed = False
        if app is not None:
            app.installEventFilter(self)
            self._filter_installed = True
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(10)
        layout.addWidget(self._create_header())
        self._add_extra_rows(layout)
        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(5)
        self.labels, self.edits = [], []
        for i in range(6):
            label = QLabel(self)
            label.setStyleSheet(theme.field_label_qss())
            edit = QLineEdit(self)
            edit.setFixedHeight(32)
            edit.setStyleSheet(theme.value_input_qss())
            edit.setCursor(Qt.IBeamCursor)
            enable_numeric_wheel(edit, edit.editingFinished.emit)
            label.setBuddy(edit)
            edit.editingFinished.connect(self.edited)
            self.labels.append(label)
            self.edits.append(edit)
            grid.addWidget(label, (i // 2) * 2, i % 2)
            grid.addWidget(edit, (i // 2) * 2 + 1, i % 2)
        layout.addLayout(grid)
        self.error_label = QLabel(self)
        self.error_label.setWordWrap(True)
        self.error_label.setStyleSheet(f"color: {theme.TEXT_2};")
        self.error_label.hide()
        layout.addWidget(self.error_label)
        self.actions_layout = QHBoxLayout()
        self.actions_layout.setSpacing(8)
        layout.addLayout(self.actions_layout)

    def _add_extra_rows(self, layout):
        """子类在标题行之后、数值区之前追加自己的行（默认不加）。"""

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 1))
        painter.setBrush(QColor(theme.BG_2))
        painter.drawRoundedRect(rect, self.CORNER_RADIUS, self.CORNER_RADIUS)

    def _create_header(self):
        header = QWidget(self)
        header.setCursor(Qt.SizeAllCursor)
        header.setToolTip("按住拖动窗口")
        row = QHBoxLayout(header)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(8)
        self.title_label = QLabel("范围", header)
        self.title_label.setStyleSheet(theme.field_label_qss())
        row.addWidget(self.title_label, 1, Qt.AlignVCenter)
        hint = QLabel(self.DRAG_HINT_TEXT, header)
        hint.setStyleSheet(
            f"color: {theme.TEXT_3}; background: transparent; font-size: 11px;"
        )
        row.addWidget(hint, 0, Qt.AlignVCenter)
        return header

    def set_title(self, text):
        self.title_label.setText(str(text))

    def set_axis_bounds(
        self,
        labels: Sequence[str],
        bounds: Optional[Sequence[float]],
    ) -> None:
        """按轴标签与物理坐标上下限刷新六个输入框；bounds 为 None 时全部置灰。"""
        label_tuple = tuple(str(name) for name in (labels or ()))
        values = tuple(float(v) for v in bounds) if bounds is not None else None
        for i, (label, edit) in enumerate(zip(self.labels, self.edits)):
            active = values is not None and i < len(values)
            axis_idx = i // 2
            name = (
                label_tuple[axis_idx]
                if active and axis_idx < len(label_tuple)
                else ("无对应维度" if not active else f"轴 {axis_idx + 1}")
            )
            text = f"{name} {'下限' if i % 2 == 0 else '上限'}"
            label.setText(text)
            label.setEnabled(active)
            edit.setEnabled(active)
            edit.setAccessibleName(text)
            edit.setText(format(values[i], ".12g") if active else "—")
        self.set_error("")

    def set_bounds(self, selection):
        """按选区刷新六个输入框的标签与数值；没有选区时全部置灰。"""
        if selection is None:
            self.set_axis_bounds((), None)
            return
        self.set_axis_bounds(axis_labels(selection), selection.bounds)

    def set_error(self, message):
        self.error_label.setText(message)
        self.error_label.setVisible(bool(message))
        self.adjustSize()

    def read_bounds(self, count):
        try:
            return tuple(float(edit.text().strip()) for edit in self.edits[:count])
        except ValueError as exc:
            raise ValueError("请输入完整的数值上下限。") from exc

    # ------------------------------------------------------------------
    # 位置：屏幕夹紧、视图内约束与按视图记忆
    # ------------------------------------------------------------------
    def _clamp_position(self, position):
        screen = (
            QApplication.screenAt(position)
            or QApplication.screenAt(self.pos())
            or QApplication.primaryScreen()
        )
        if screen is None:
            return position
        area = screen.availableGeometry()
        x = max(area.left(), min(position.x(), area.right() - self.width() + 1))
        y = max(area.top(), min(position.y(), area.bottom() - self.height() + 1))
        return QPoint(x, y)

    def _clamp_into(self, position, rect):
        """尽量把浮窗夹进 rect（活动视图）；放不下时贴左 / 贴上，不越出视图。"""
        if rect is None or rect.isEmpty():
            return position
        low_x = rect.left() + POPUP_MARGIN
        high_x = rect.right() - self.width() - POPUP_MARGIN + 1
        low_y = rect.top() + POPUP_MARGIN
        high_y = rect.bottom() - self.height() - POPUP_MARGIN + 1
        x = low_x if high_x < low_x else min(max(position.x(), low_x), high_x)
        y = low_y if high_y < low_y else min(max(position.y(), low_y), high_y)
        return QPoint(x, y)

    def _default_position(self, anchor, view_rect):
        """默认落点：活动视图内、工具条左侧；没有视图范围时退回工具条下方。"""
        if anchor is not None:
            anchor_origin = anchor.mapToGlobal(anchor.rect().topLeft())
            if view_rect is not None and not view_rect.isEmpty():
                position = QPoint(
                    anchor_origin.x() - self.width() - POPUP_MARGIN, anchor_origin.y()
                )
                return self._clamp_into(position, view_rect)
            return QPoint(
                anchor_origin.x() + (anchor.width() - self.width()) // 2,
                anchor_origin.y() + anchor.height() + POPUP_MARGIN,
            )
        if view_rect is not None and not view_rect.isEmpty():
            center = view_rect.center()
            return self._clamp_into(
                QPoint(center.x() - self.width() // 2, center.y() - self.height() // 2),
                view_rect,
            )
        screen = QApplication.primaryScreen()
        area = screen.availableGeometry() if screen is not None else None
        center = area.center() if area is not None else QPoint(self.width(), self.height())
        return QPoint(center.x() - self.width() // 2, center.y() - self.height() // 2)

    def forget_positions(self):
        """清掉所有视图记住的位置（换源、窗口布局重置时用）。"""
        self._user_positions.clear()

    # ------------------------------------------------------------------
    # 让位：别的顶层窗口在前时不显示、不提层
    # ------------------------------------------------------------------
    def _host_window(self):
        parent = self.parentWidget()
        return parent.window() if parent is not None else None

    def _layer_blocked(self):
        return layer_blocked(self._host_window())

    def _host_ready(self) -> bool:
        """宿主窗口是否允许显示浮窗：隐藏 / 最小化时 ``show()`` 会把浮窗留在桌面上。"""
        host = self._host_window()
        if host is None:
            return True
        try:
            if host.isMinimized():
                return False
            if host.isVisible():
                return True
            # 从未显示过的宿主（如离屏单测里独立的工具按钮）没有原生窗口，谈不上
            # 隐藏到后台；已经创建过原生窗口的宿主则必须可见。
            return host.windowHandle() is None
        except RuntimeError:
            return False

    def hide(self):
        # 显式收起：用户或宿主不要它显示了。
        self._desired_visible = False
        super().hide()

    def eventFilter(self, watched, event):
        try:
            if watched is self:
                return False
            if (
                event.type() == QEvent.WindowStateChange
                and watched is self._host_window()
            ):
                # 最小化 / 还原：让位窗口在别的顶层窗口事件里未必出现，必须自己跟。
                defer(self, 0, self._sync_visibility)
            elif is_layer_event(watched, event) and not is_layer_window(watched):
                defer(self, 0, self._sync_visibility)
        except RuntimeError:
            # 应用级过滤器：事件投递期间本浮窗可能已被销毁。
            pass
        return False

    def _sync_visibility(self):
        if not self._desired_visible:
            return
        if self._layer_blocked() or not self._host_ready():
            if self.isVisible():
                # 只收窗口，不改「想显示」的状态。
                super().hide()
            return
        if not self.isVisible():
            self.show()
            raise_overlay(self, self._host_window())

    def show_at(self, position, *, view_key=None, view_rect=None):
        """在指定全局位置打开；给了视图范围就先夹进视图，之后拖动记住的位置归这个视图键。"""
        self.adjustSize()
        self._view_key = view_key
        if view_rect is not None:
            position = self._clamp_into(position, view_rect)
        self.move(self._clamp_position(position))
        self._desired_visible = True
        if self._layer_blocked() or not self._host_ready():
            # 别的顶层窗口在前或宿主不可见 / 最小化：先收起，回到前台再原样显示。
            if self.isVisible():
                super().hide()
            return
        self.show()
        raise_overlay(self, self._host_window())

    def show_near(self, anchor=None, *, view_key=None, view_rect=None):
        """在活动视图里、工具条左侧打开；这个视图拖动过则沿用它记住的位置。"""
        self.adjustSize()
        remembered = self._user_positions.get(view_key)
        if remembered is not None:
            self.show_at(remembered, view_key=view_key)
            return
        self.show_at(self._default_position(anchor, view_rect), view_key=view_key)

    # ------------------------------------------------------------------
    # 拖动：标题行与空白处按下即整窗移动，输入框等子控件照常吃自己的事件
    # ------------------------------------------------------------------
    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton and self._drag_offset is None:
            self._drag_offset = event.globalPos() - self.frameGeometry().topLeft()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None and event.buttons() & Qt.LeftButton:
            self.move(self._clamp_position(event.globalPos() - self._drag_offset))
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_offset is not None and event.button() == Qt.LeftButton:
            self._drag_offset = None
            self._user_positions[self._view_key] = self.pos()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key_Escape:
            self.hide()
            event.accept()
        else:
            super().keyPressEvent(event)

    def dispose(self):
        """插件停用/热重载时彻底销毁浮窗：移除应用级过滤器并释放顶层窗口。"""
        try:
            app = QApplication.instance()
            if app is not None and getattr(self, "_filter_installed", False):
                app.removeEventFilter(self)
        except Exception:
            pass
        self._filter_installed = False
        self._desired_visible = False
        try:
            self.hide()
            self.close()
        except Exception:
            pass
        self.deleteLater()


__all__ = ["FloatingBoundsPopup", "POPUP_MARGIN"]
