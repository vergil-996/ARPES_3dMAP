"""裁剪工具的范围浮窗与控制器。

裁剪工具每页最多一个无编号草稿，浮窗底部并排「裁剪」「置空」，点一下直接执行。
浮窗基类 FloatingBoundsPopup 只管界面（标题行、六个数值输入、错误提示、拖动、
让位与按视图记忆位置）；「框选工具」在 selection_box_controls 里复用它。
"""
from dataclasses import replace

from PyQt5.QtCore import QEvent, QObject, QPoint, QRectF, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QCursor, QPainter, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.core.crop_model import axis_labels, reorient_volume_selection, selection_for_context
from bandscope.ui.floating_layer import defer, is_layer_event, is_layer_window, layer_blocked
from bandscope.ui.numeric_wheel import enable_numeric_wheel


#: 浮窗与工具条 / 视图边缘之间留的间距。
POPUP_MARGIN = 8


class FloatingBoundsPopup(QFrame):
    """无边框常驻浮窗：标题行 + 六个数值输入 + 错误提示 + 子类自填的操作行。

    用 Qt.Tool 而不是 Qt.Popup：窗口由工具栏的开关打开，是常驻浮窗——不抢鼠标、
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

    def set_bounds(self, selection):
        """按选区刷新六个输入框的标签与数值；没有选区时全部置灰。"""
        labels = axis_labels(selection) if selection else ()
        for i, (label, edit) in enumerate(zip(self.labels, self.edits)):
            active = selection is not None and i < len(selection.bounds)
            name = labels[i // 2] if active else "无对应维度"
            text = f"{name} {'下限' if i % 2 == 0 else '上限'}"
            label.setText(text)
            label.setEnabled(active)
            edit.setEnabled(active)
            edit.setAccessibleName(text)
            edit.setText(format(selection.bounds[i], ".12g") if active else "—")
        self.set_error("")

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
                position = QPoint(anchor_origin.x() - self.width() - POPUP_MARGIN, anchor_origin.y())
                return self._clamp_into(position, view_rect)
            return QPoint(
                anchor_origin.x() + (anchor.width() - self.width()) // 2,
                anchor_origin.y() + anchor.height() + POPUP_MARGIN,
            )
        if view_rect is not None and not view_rect.isEmpty():
            center = view_rect.center()
            return self._clamp_into(
                QPoint(center.x() - self.width() // 2, center.y() - self.height() // 2), view_rect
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
    def _layer_blocked(self):
        parent = self.parentWidget()
        return layer_blocked(parent.window() if parent is not None else None)

    def hide(self):
        # 显式收起：用户或宿主不要它显示了。
        self._desired_visible = False
        super().hide()

    def eventFilter(self, watched, event):
        try:
            if (
                watched is not self
                and is_layer_event(watched, event)
                and not is_layer_window(watched)
            ):
                defer(self, 0, self._sync_visibility)
        except RuntimeError:
            # 应用级过滤器：事件投递期间本浮窗可能已被销毁。
            pass
        return False

    def _sync_visibility(self):
        if not self._desired_visible:
            return
        if self._layer_blocked():
            if self.isVisible():
                # 只收窗口，不改「想显示」的状态。
                super().hide()
            return
        if not self.isVisible():
            self.show()
            self.raise_()

    def show_at(self, position, *, view_key=None, view_rect=None):
        """在指定全局位置打开；给了视图范围就先夹进视图，之后拖动记住的位置归这个视图键。"""
        self.adjustSize()
        self._view_key = view_key
        if view_rect is not None:
            position = self._clamp_into(position, view_rect)
        self.move(self._clamp_position(position))
        self._desired_visible = True
        if self._layer_blocked():
            # 别的顶层窗口在前：浮窗不能压在它上面，先收起，宿主回到前台再原样显示。
            if self.isVisible():
                super().hide()
            return
        self.show()
        self.raise_()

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

class CropPopup(FloatingBoundsPopup):
    """裁剪工具的范围浮窗：标题固定「裁剪范围」，底部并排「裁剪」「置空」一键执行。"""

    #: 发出 "crop" 或 "erase"：点了哪个按钮就执行哪个操作。
    apply_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("crop_popup")
        self.set_title("裁剪范围")
        self.crop_button = QPushButton("裁剪", self)
        self.crop_button.setFixedHeight(34)
        theme.style_push_button(self.crop_button, "primary")
        self.crop_button.clicked.connect(lambda: self.apply_requested.emit("crop"))
        self.actions_layout.addWidget(self.crop_button, 1)
        self.erase_button = QPushButton("置空", self)
        self.erase_button.setFixedHeight(34)
        theme.style_push_button(self.erase_button, "secondary")
        self.erase_button.clicked.connect(lambda: self.apply_requested.emit("erase"))
        self.actions_layout.addWidget(self.erase_button, 1)
        self.set_selection(None)

    def set_selection(self, selection):
        self.set_bounds(selection)
        self.crop_button.setEnabled(selection is not None)
        self.erase_button.setEnabled(selection is not None)


def _default_crop_selection(context, e_flip):
    """裁剪草稿的初始范围：三维取整幅，二维内缩一成（整幅选框贴在坐标轴上不好拖）。"""
    default = selection_for_context(context, e_flip=e_flip)
    if default is None or default.view != "2d":
        return default
    bounds = []
    for low, high in zip(default.bounds[::2], default.bounds[1::2]):
        inset = (high - low) * 0.1
        bounds.extend((low + inset, high - inset))
    return replace(default, bounds=tuple(bounds))


class CropController(QObject):
    """裁剪工具：每页最多一个无编号草稿，浮窗里选「裁剪」或「置空」后执行。

    草稿按页保存（页面重渲染时原样恢复）；工具关闭或视图失焦时 deactivate() 收起
    浮窗并停用，但不清草稿——回到那一页再开工具，盒框还在。
    """

    selection_changed = pyqtSignal()
    #: 发出 "crop" 或 "erase"。
    apply_requested = pyqtSignal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.popup = CropPopup(parent)
        self.cursor = QCursor(Qt.CrossCursor)
        self.enabled = False
        self.page_id = None
        self.selection = None
        self._drafts = {}
        self._context = None
        self._e_flip = False
        self._syncing = False
        self.popup.edited.connect(self.commit_edits)
        self.popup.apply_requested.connect(self._apply)

    # ------------------------------------------------------------------ 读取
    def selection_for_page(self, page_id=None):
        page_id = self.page_id if page_id is None else page_id
        return self._drafts.get(page_id)

    def has_draft(self, page_id=None):
        return self.selection_for_page(page_id) is not None

    # ------------------------------------------------------------------ 内部
    def _sync_popup(self):
        self._syncing = True
        try:
            self.popup.set_selection(self.selection)
        finally:
            self._syncing = False

    def _set_selection(self, selection, *, notify=True):
        if self.page_id is not None:
            if selection is None:
                self._drafts.pop(self.page_id, None)
            else:
                self._drafts[self.page_id] = selection
        self.selection = selection
        self._sync_popup()
        if notify:
            self.selection_changed.emit()

    # ------------------------------------------------------------------ 页面与草稿
    def activate(self, page_id, context, *, e_flip=False):
        """切到这一页：恢复它已有的草稿；没有草稿就留空（工具开启时再生成）。"""
        if self.page_id != page_id:
            self.popup.hide()
        self.page_id = page_id
        if context is not None:
            self._context = context
        self._e_flip = e_flip
        saved = self._drafts.get(page_id)
        default = selection_for_context(context, e_flip=e_flip) if context is not None else None
        if saved is not None and default is not None:
            if (saved.view, saved.axes) != (default.view, default.axes):
                # 页面已经换成另一种视图 / 坐标轴：旧草稿不再适用。
                self._drafts.pop(page_id, None)
                saved = None
            else:
                saved = reorient_volume_selection(context, saved, e_flip)
        self._set_selection(saved, notify=False)

    def ensure_draft(self):
        """保证当前页有草稿；没有就按页面上下文生成一个（只在工具开启时调用）。"""
        if self.selection is not None or self.page_id is None or self._context is None:
            return self.selection
        selection = _default_crop_selection(self._context, self._e_flip)
        if selection is None:
            return None
        self._set_selection(selection)
        return selection

    def set_selection(self, selection, *, notify=True):
        self._set_selection(selection, notify=notify)

    def update_selection(self, selection, *, notify=True):
        self._set_selection(selection, notify=notify)

    def commit_edits(self):
        if self._syncing or self.selection is None:
            return False
        try:
            selection = replace(self.selection, bounds=self.popup.read_bounds(len(self.selection.bounds)))
        except ValueError as exc:
            self.popup.set_error(str(exc))
            return False
        changed = selection != self.selection
        self._set_selection(selection, notify=changed)
        return True

    def _apply(self, operation):
        if self.commit_edits():
            self.apply_requested.emit(operation)

    # ------------------------------------------------------------------ 清理
    def deactivate(self):
        """工具关闭 / 视图失焦：收起浮窗并停用，页面草稿留着。"""
        self.popup.hide()
        self.enabled = False
        self.page_id = None
        self.selection = None
        self._context = None
        self._e_flip = False
        self._sync_popup()

    def clear(self):
        self.deactivate()
        self._drafts.clear()

    def remove_page(self, page_id):
        self._drafts.pop(page_id, None)
        if self.page_id == page_id:
            self.deactivate()

    def dispose(self):
        """插件停用：收起控制器并销毁浮窗（草稿随插件实例释放）。"""
        self.deactivate()
        self._drafts.clear()
        self.popup.dispose()
