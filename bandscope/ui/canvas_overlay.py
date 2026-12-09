"""画布右侧的视角预设与常用操作工具条。"""
from PyQt5.QtCore import (
    QEasingCurve,
    QEvent,
    QPoint,
    QPropertyAnimation,
    QRect,
    QRectF,
    QSize,
    Qt,
    QSignalBlocker,
    pyqtSignal,
)
from PyQt5.QtGui import QColor, QCursor, QIcon, QPainter, QPen
from PyQt5.QtWidgets import (
    QApplication,
    QFrame,
    QVBoxLayout,
    QWidget,
)

from bandscope.ui import theme
from bandscope.ui.floating_layer import (
    defer,
    foreign_windows,
    is_layer_event,
    is_layer_window,
    layer_blocked,
)
from bandscope.ui.fluent_icon import FluentIconEngine
from bandscope.ui.rotation_dial import RotationDialPanel
from bandscope.ui.ui_controls import ActionButton


class _RotationActionButton(ActionButton):
    def paintEvent(self, event):
        super().paintEvent(event)
        painter = QPainter(self)
        painter.setRenderHint(QPainter.TextAntialiasing)
        painter.setPen(QColor(theme.ACCENT_ON if self.isChecked() else theme.TEXT_2))
        font = painter.font()
        font.setBold(True)
        font.setPixelSize(9)
        painter.setFont(font)
        painter.drawText(self.rect().adjusted(12, 10, -2, -1), Qt.AlignRight | Qt.AlignBottom, "Z")


class _LetterActionButton(ActionButton):
    def __init__(self, letter, parent=None):
        super().__init__(parent)
        self._letter = letter
        self.setProperty("iconLetter", letter)
        self.apply_theme()

    def apply_theme(self):
        paths = {
            "E": "M11 3H5V13H11M5 8H10",
            "T": "M4 3H12M8 3V13",
        }
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
            f'<path d="{paths[self._letter]}" fill="none" stroke="{theme.TEXT_2}" '
            'stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/>'
            '</svg>'
        ).encode("utf-8")
        self.setIcon(QIcon(FluentIconEngine(svg)))


class _RoundedPanel(QFrame):
    """顶层透明浮窗里的圆角卡片：自己画背景，四角不露原生方角。

    Windows 上原生 WS_CHILD 不支持逐像素 Alpha，所以浮层一律做成顶层
    Qt.Tool | Qt.FramelessWindowHint + WA_TranslucentBackground，背景与描边
    在 paintEvent 里按主题色抗锯齿绘制（不再用 SetWindowRgn 硬裁剪）。
    """

    def __init__(self, parent=None, *, radius=7):
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self._radius = int(radius)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 1))
        painter.setBrush(QColor(theme.BG_2))
        painter.drawRoundedRect(rect, self._radius, self._radius)


class _DragHandle(QFrame):
    """工具条顶部的拖动把手：按住拖动整条，双击复位到默认右上角。"""

    drag_pressed = pyqtSignal(object)
    drag_moved = pyqtSignal(object)
    drag_released = pyqtSignal()
    reset_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("canvas_tool_drag_handle")
        self.setFixedSize(20, 5)
        self.setCursor(Qt.SizeAllCursor)
        self.setToolTip("按住拖动工具条")
        self.setAttribute(Qt.WA_StyledBackground, True)
        self.setStyleSheet(
            "QFrame#canvas_tool_drag_handle {"
            f" background-color: {theme.BORDER_HEX}; border: none; border-radius: 2px; }}"
        )
        # 打开鼠标跟踪：没有按下键状态的移动事件也要收到（合成事件不带 buttons）。
        self.setMouseTracking(True)
        self._pressed = False

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = True
            self.drag_pressed.emit(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        # 按下状态自己记：合成事件（QTest）不带 buttons()，真实鼠标靠它也够。
        if self._pressed:
            self.drag_moved.emit(event.globalPos())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._pressed and event.button() == Qt.LeftButton:
            self._pressed = False
            self.drag_released.emit()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._pressed = False
            self.reset_requested.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)


class CanvasToolOverlay(QFrame):
    #: 工具条内边距：顶层透明浮窗不需要再给原生遮罩留余量。
    PADDING = 4
    #: 圆角半径。
    CORNER_RADIUS = 7
    #: 失焦淡出 / 聚焦淡入的时长（毫秒）。
    FADE_DURATION_MS = 200
    #: 判定可用高度时给所属视图留的余量（顶部停靠留白 + 底部余量）。
    HEIGHT_RESERVE = 24
    #: 预设显隐与紧凑判定的滞回带：尺寸只差几像素时保持上一轮结果，不来回翻。
    HYSTERESIS_PX = 8
    reset_requested = pyqtSignal()
    focus_requested = pyqtSignal(bool)
    view_preset_requested = pyqtSignal(str)
    slice_requested = pyqtSignal(str)
    return_3d_requested = pyqtSignal()
    rotation_preview = pyqtSignal(float)
    rotation_committed = pyqtSignal(float)
    selection_toggled = pyqtSignal(bool)
    edc_requested = pyqtSignal()
    slice_dos_requested = pyqtSignal()
    new_region_requested = pyqtSignal()

    def __init__(self, parent):
        # 顶层无边框透明浮窗：Windows 上由 DWM 硬件合成，8-bit 抗锯齿圆角，
        # 2D 与 3D 画布上都不会再留灰边。parent 仍是所属视图的渲染栈（所有权、
        # 销毁与 theme.apply_widget_theme 遍历都靠它），坐标也仍以它为基准。
        super().__init__(parent, Qt.Tool | Qt.FramelessWindowHint)
        self.setObjectName("canvas_tool_overlay")
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)
        self.setStyleSheet(
            "QFrame#canvas_tool_overlay { background: transparent; border: none; }"
        )
        layout = QVBoxLayout(self)
        padding = self.PADDING
        layout.setContentsMargins(padding, padding, padding, padding)
        layout.setSpacing(4)
        self._3d_active = False
        self._return_active = False
        self._separators = []
        # 位置记忆（会话内、按视图）与聚焦状态。
        self._user_position = None
        #: 记忆位置占所属视图宽高的比例：视图尺寸变了（放大 / 缩小 / 窗口缩放）
        #: 按它换算落点，位置本身只记当前视图里的像素。
        self._user_ratio = None
        self._drag_offset = None
        self._focused = True
        self._fade_animation = None
        self._fade_hide_after = False
        # 暂时收起状态与上一次的紧凑布局结果。
        self._suspending = False
        self._host_suspended = False
        self._suspended_panels = (False, False)
        self._compact = False
        #: 上一轮预设按钮组是否显示：滞回判定的输入。
        self._presets_shown = False
        #: 淡入淡出期间攒下的重排请求：动画结束时一次性落定。
        self._relayout_pending = False
        #: 兜底定时器是否已挂：动画被节流时也要把攒下的重排落定。
        self._relayout_guard_armed = False
        self._last_parent_size = parent.size() if parent is not None else None
        self.setMouseTracking(True)
        # 拖动把手：按住拖动整条，双击复位到默认右上角。
        self.drag_handle = _DragHandle(self)
        self.drag_handle.drag_pressed.connect(self._begin_drag)
        self.drag_handle.drag_moved.connect(self._drag_to)
        self.drag_handle.drag_released.connect(self._end_drag)
        self.drag_handle.reset_requested.connect(self.clear_user_position)
        layout.addWidget(self.drag_handle, 0, Qt.AlignHCenter)

        self.preset_container = QFrame(self)
        preset_layout = QVBoxLayout(self.preset_container)
        preset_layout.setContentsMargins(0, 0, 0, 0)
        preset_layout.setSpacing(2)
        self.preset_buttons = {}
        for key, label in (("3d", "3D"), ("xy", "XY"), ("xz", "XZ"), ("yz", "YZ")):
            button = ActionButton(self.preset_container)
            button.setText(label)
            button.setCheckable(key == "3d")
            button.setChecked(key == "3d")
            button.setFixedSize(34, 26)
            button.setToolTip({
                "3d": "等轴三维视图；在切片页返回三维来源",
                "xy": "新建 XY 切片（沿 E 轴积分）",
                "xz": "新建 XZ 切片（沿 Y 轴积分）",
                "yz": "新建 YZ 切片（沿 X 轴积分）",
            }[key])
            button.setStyleSheet(theme.nav_tab_qss())
            button.clicked.connect(lambda _checked=False, preset=key: self._select_preset(preset))
            self.preset_buttons[key] = button
            preset_layout.addWidget(button)
        layout.addWidget(self.preset_container, 0, Qt.AlignHCenter)

        self.reset_button = ActionButton(self)
        self._configure_button(self.reset_button, "重置视角", "ic_fluent_arrow_reset_regular")
        self.reset_button.clicked.connect(self.reset_requested.emit)
        layout.addWidget(self.reset_button, 0, Qt.AlignHCenter)
        layout.addWidget(self._separator(), 0, Qt.AlignHCenter)

        self.view_container = QFrame(self)
        view_layout = QVBoxLayout(self.view_container)
        self._view_layout = view_layout
        view_layout.setContentsMargins(0, 0, 0, 0)
        view_layout.setSpacing(4)
        self.switch_axes = ActionButton(self.view_container)
        self.switch_axes.setCheckable(True)
        self._configure_button(self.switch_axes, "显示坐标", "ic_fluent_grid_regular")
        self.switch_axes.setToolTip("显示坐标")
        self.switch_flip = ActionButton(self.view_container)
        self.switch_flip.setCheckable(True)
        self._configure_button(self.switch_flip, "图像翻转", "ic_fluent_flip_horizontal_regular")
        self.switch_flip.setToolTip("图像翻转")
        self.rotation_button = _RotationActionButton(self.view_container)
        self.rotation_button.setCheckable(True)
        self._configure_button(
            self.rotation_button, "Z 轴旋转", "ic_fluent_arrow_rotate_clockwise_regular"
        )
        for button in (self.switch_axes, self.switch_flip, self.rotation_button):
            view_layout.addWidget(button, 0, Qt.AlignHCenter)
        layout.addWidget(self.view_container, 0, Qt.AlignHCenter)
        layout.addWidget(self._separator(), 0, Qt.AlignHCenter)

        self.rotation_panel = RotationDialPanel(self)
        self.edit_rotation = self.rotation_panel.edit_rotation
        self._suppress_rotation_click = False
        self.rotation_button.clicked.connect(self.toggle_rotation_panel)
        self.rotation_panel.rotation_preview.connect(self.rotation_preview)
        self.rotation_panel.rotation_committed.connect(self.rotation_committed)
        self.rotation_panel.angle_presented.connect(self._on_rotation_angle_presented)
        self.rotation_panel.closed.connect(self._on_rotation_panel_closed)
        self._on_rotation_angle_presented(0.0)

        # 每套工具条自建裁剪 / 裁空 / 导出按钮：宿主单例被反复 setParent 会让
        # 旧视图的工具条丢掉这三个按钮。
        self.crop_button = ActionButton(self)
        self.crop_button.setCheckable(True)
        self.erase_button = ActionButton(self)
        self.erase_button.setCheckable(True)
        self.export_button = ActionButton(self)
        self.export_button.setCheckable(False)
        self.selection_button = ActionButton(self)
        self.selection_button.setCheckable(True)
        self._configure_button(
            self.selection_button, "框选范围", "ic_fluent_select_object_regular"
        )
        layout.addWidget(self.selection_button, 0, Qt.AlignHCenter)
        for button, name, icon, hint in (
            (
                self.crop_button,
                "裁剪",
                "ic_fluent_crop_regular",
                "开启裁剪：在画布上拖动选区；Esc 退出裁剪模式",
            ),
            (
                self.erase_button,
                "裁空",
                "ic_fluent_eraser_regular",
                "开启裁空：在画布上拖动选区；Esc 退出裁空模式",
            ),
        ):
            self._configure_button(button, name, icon)
            button.setToolTip(hint)
            layout.addWidget(button, 0, Qt.AlignHCenter)
        self._configure_button(
            self.export_button, "导出结果", "ic_fluent_arrow_export_regular"
        )
        layout.addWidget(self.export_button, 0, Qt.AlignHCenter)

        self.selection_panel = _RoundedPanel(parent)
        self.selection_panel.setObjectName("canvas_selection_panel")
        selection_layout = QVBoxLayout(self.selection_panel)
        self._selection_layout = selection_layout
        selection_layout.setContentsMargins(4, 4, 4, 4)
        selection_layout.setSpacing(4)
        self.edc_button = _LetterActionButton("E", self.selection_panel)
        self.slice_dos_button = _LetterActionButton("T", self.selection_panel)
        self.new_region_button = ActionButton(self.selection_panel)
        for button, name, icon in (
            (self.edc_button, "生成 EDC", None),
            (self.slice_dos_button, "切片内强度积分", None),
            (self.new_region_button, "新增框选范围", "ic_fluent_add_regular"),
        ):
            button.setParent(self.selection_panel)
            self._configure_button(button, name, icon)
            selection_layout.addWidget(button, 0, Qt.AlignHCenter)
        self.selection_panel.hide()
        self.selection_button.toggled.connect(self._on_selection_toggled)
        self.edc_button.clicked.connect(self.edc_requested.emit)
        self.slice_dos_button.clicked.connect(self.slice_dos_requested.emit)
        self.new_region_button.clicked.connect(self.new_region_requested.emit)

        self._focus_separator = self._separator()
        layout.addWidget(self._focus_separator, 0, Qt.AlignHCenter)
        self.focus_button = ActionButton(self)
        self.focus_button.setCheckable(True)
        self._configure_button(self.focus_button, "专注画布", "ic_fluent_full_screen_maximize_regular")
        self.focus_button.toggled.connect(self._on_focus_toggled)
        self.focus_button.toggled.connect(self.focus_requested)
        layout.addWidget(self.focus_button, 0, Qt.AlignHCenter)
        #: 单一视图下没有「放大 / 恢复」可切：宿主会让按钮连同分隔线一起收起。
        self._focus_available = True
        # 初始提示按「未放大」写一次：按钮上的说明始终是下一步动作。
        self._on_focus_toggled(False)
        self.adjustSize()
        app = QApplication.instance()
        if app is not None:
            app.installEventFilter(self)
        # 浮窗默认不显示：所属视图已经可见时（复用池里接手的渲染面）下一拍补一次同步。
        defer(self, 0, self._sync_visibility)

    def install_path_button(self, button):
        self.path_button = button
        button.setParent(self)
        self._configure_button(button, "折线路径切片", "ic_fluent_bezier_curve_square_regular")
        button.setCheckable(True)
        button.setToolTip("折线路径切片：左键加点，双击节点改名，右键生成")
        layout = self.layout()
        layout.insertWidget(max(0, layout.indexOf(self.selection_button)), button, 0, Qt.AlignHCenter)
        button.hide()
        self.reposition()

    def set_path_available(self, available):
        button = getattr(self, "path_button", None)
        if button is not None:
            button.setVisible(bool(available))
            self.reposition()

    def set_selection_panel_visible(self, visible):
        visible = bool(visible)
        self.selection_button.setChecked(visible)
        self._set_selection_panel_visible(visible)

    def close_selection_panel(self):
        self.selection_button.setChecked(False)
        self.selection_panel.hide()

    def _on_selection_toggled(self, checked):
        self._set_selection_panel_visible(checked)
        self.selection_toggled.emit(checked)

    def _set_selection_panel_visible(self, visible):
        if visible:
            if self._layer_blocked():
                self._defer_panels(selection=True)
                return
            self._position_selection_panel()
            self.selection_panel.show()
            self.selection_panel.raise_()
            return
        self.selection_panel.hide()
        if self._host_suspended:
            self._suspended_panels = (False, self._suspended_panels[1])

    @staticmethod
    def _global_rect(widget):
        return QRect(widget.mapToGlobal(QPoint(0, 0)), widget.size())

    @staticmethod
    def _screen_bounds(anchor):
        screen = QApplication.screenAt(anchor.center()) or QApplication.primaryScreen()
        if screen is None:
            return QRect()
        return screen.availableGeometry()

    @staticmethod
    def _fit_panel_position(size, anchor, bounds, obstacles):
        def clamped(x, y):
            return QPoint(
                max(bounds.left(), min(x, bounds.right() - size.width() + 1)),
                max(bounds.top(), min(y, bounds.bottom() - size.height() + 1)),
            )

        preferred = QPoint(
            anchor.left() - size.width() - 8,
            anchor.center().y() - size.height() // 2,
        )
        centered_x = anchor.center().x() - size.width() // 2
        candidates = [
            preferred,
            QPoint(centered_x, anchor.top() - size.height() - 8),
            QPoint(centered_x, anchor.bottom() + 9),
            QPoint(anchor.right() + 9, preferred.y()),
            bounds.topLeft(),
            QPoint(bounds.right() - size.width() + 1, bounds.top()),
            QPoint(bounds.left(), bounds.bottom() - size.height() + 1),
            QPoint(bounds.right() - size.width() + 1, bounds.bottom() - size.height() + 1),
        ]
        for obstacle in obstacles:
            candidates.extend((
                QPoint(obstacle.left() - size.width() - 8, preferred.y()),
                QPoint(obstacle.right() + 9, preferred.y()),
                QPoint(centered_x, obstacle.top() - size.height() - 8),
                QPoint(centered_x, obstacle.bottom() + 9),
            ))

        best = None
        best_score = None
        seen = set()
        for candidate in candidates:
            position = clamped(candidate.x(), candidate.y())
            key = (position.x(), position.y())
            if key in seen:
                continue
            seen.add(key)
            rect = QRect(position, size)
            overlap = 0
            for obstacle in obstacles:
                intersection = rect.intersected(obstacle)
                overlap += max(0, intersection.width()) * max(0, intersection.height())
            score = (overlap, (position - preferred).manhattanLength())
            if best_score is None or score < best_score:
                best = position
                best_score = score
            if overlap == 0 and score[1] == 0:
                break
        return best if best is not None else bounds.topLeft()

    def _layout_obstacles(self, exclude):
        obstacles = []
        for panel in (self.selection_panel, self.rotation_panel):
            if panel is not exclude and panel.isVisible():
                obstacles.append(self._global_rect(panel))
        for widget in QApplication.topLevelWidgets():
            if widget.objectName() == "crop_popup" and widget.isVisible():
                obstacles.append(self._global_rect(widget))
        return obstacles

    def _position_selection_panel(self):
        parent = self.parentWidget()
        if parent is None:
            return
        panel = self.selection_panel
        available_height = max(0, parent.height() - 24)
        compact = panel.sizeHint().height() > available_height
        self._selection_layout.setSpacing(0 if compact else 4)
        self._selection_layout.setContentsMargins(4, 2 if compact else 4, 4, 2 if compact else 4)
        panel.adjustSize()
        anchor = self._global_rect(self.selection_button)
        bounds = self._screen_bounds(anchor).intersected(self._global_rect(parent))
        if bounds.isEmpty():
            bounds = self._global_rect(parent)
        position = self._fit_panel_position(
            panel.size(), anchor, bounds, self._layout_obstacles(panel)
        )
        # 次级栏是顶层浮窗：直接用全局坐标，不再换回视图坐标。
        panel.move(position)

    def rotation_angle(self):
        return self.rotation_panel.current_angle()

    def set_rotation_angle(self, angle):
        self.rotation_panel.set_angle(angle)

    def toggle_rotation_panel(self):
        if self._suppress_rotation_click:
            self._suppress_rotation_click = False
            self._sync_rotation_button()
            return
        if self.rotation_panel.isVisible():
            self.close_rotation_panel()
        else:
            self.show_rotation_panel()

    def show_rotation_panel(self):
        self._suppress_rotation_click = False
        if self._layer_blocked():
            self._defer_panels(rotation=True)
            return
        self._position_rotation_panel()
        self.rotation_panel.show()
        self.rotation_panel.raise_()
        self._sync_rotation_button()

    def close_rotation_panel(self, *, commit=True):
        if self._host_suspended:
            self._suspended_panels = (self._suspended_panels[0], False)
        if not self.rotation_panel.isVisible():
            self._sync_rotation_button()
            return
        if commit:
            self.rotation_panel.finish_editing()
            self.rotation_panel.hide()
        else:
            self.rotation_panel.dismiss()
        self._sync_rotation_button()

    def _position_rotation_panel(self):
        panel = self.rotation_panel
        panel.adjustSize()
        anchor = self._global_rect(self.rotation_button)
        bounds = self._screen_bounds(anchor)
        if bounds.isEmpty():
            return
        position = self._fit_panel_position(
            panel.size(), anchor, bounds, self._layout_obstacles(panel)
        )
        panel.move(position)

    # ---------------------------------------------------------------- 拖动
    def _begin_drag(self, global_pos):
        if self._drag_offset is not None:
            return
        self._drag_offset = QPoint(global_pos) - self.mapToGlobal(QPoint(0, 0))

    def _drag_to(self, global_pos):
        parent = self.parentWidget()
        if parent is None or self._drag_offset is None:
            return
        target = parent.mapFromGlobal(QPoint(global_pos) - self._drag_offset)
        self._remember_position(self._clamp_position(target), parent)
        self.move(parent.mapToGlobal(self._user_position))
        self._reposition_panels()

    def _end_drag(self):
        self._drag_offset = None

    def _clamp_position(self, point):
        """工具条整体必须留在所属视图的渲染栈里。"""
        parent = self.parentWidget()
        if parent is None:
            return QPoint(point)
        area = parent.rect()
        max_x = max(0, area.width() - self.width())
        max_y = max(0, area.height() - self.height())
        return QPoint(
            max(0, min(int(point.x()), max_x)),
            max(0, min(int(point.y()), max_y)),
        )

    def _parent_size_changed(self, parent):
        size = parent.size()
        previous = getattr(self, "_last_parent_size", None)
        self._last_parent_size = size
        if previous is None:
            return False
        return previous != size

    def _reposition_panels(self):
        if self._layer_blocked():
            self._suspend()
            return
        if self.selection_panel.isVisible():
            self._position_selection_panel()
            self.selection_panel.raise_()
        if self.rotation_panel.isVisible():
            self._position_rotation_panel()

    def mousePressEvent(self, event):
        if event.button() == Qt.LeftButton:
            self._begin_drag(event.globalPos())
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_offset is not None:
            self._drag_to(event.globalPos())
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if self._drag_offset is not None and event.button() == Qt.LeftButton:
            self._end_drag()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    # ---------------------------------------------------------------- 位置记忆
    @staticmethod
    def _ratio_of(point, parent):
        """落点占所属视图宽高的比例；视图尺寸不可用时不记比例（按绝对像素处理）。"""
        if parent is None or parent.width() <= 1 or parent.height() <= 1:
            return None
        return (point.x() / parent.width(), point.y() / parent.height())

    @staticmethod
    def _valid_ratio(ratio):
        """存档里的比例是否可用：两个有限数。"""
        try:
            return (
                ratio is not None
                and len(ratio) == 2
                and all(isinstance(value, (int, float)) for value in ratio)
            )
        except TypeError:
            return False

    def _remember_position(self, point, parent):
        """记下工具条的落点：当前视图里的像素位置 + 它占视图宽高的比例。"""
        self._user_position = QPoint(point)
        self._user_ratio = self._ratio_of(self._user_position, parent)

    def _rescaled_user_position(self, parent):
        """按所属视图的当前尺寸换算记忆位置，再夹进视图里。

        记忆是比例：视图放大 / 缩小后按比例换算，夹紧只影响这一次的落点，不改记忆，
        所以缩小时被夹到边上、再放大时仍回到原来的相对位置。
        """
        if self._user_position is None:
            return None
        ratio = self._user_ratio
        if ratio is None or parent.width() <= 1 or parent.height() <= 1:
            return self._clamp_position(self._user_position)
        return self._clamp_position(
            QPoint(
                int(round(ratio[0] * parent.width())),
                int(round(ratio[1] * parent.height())),
            )
        )

    def set_user_position(self, point):
        if point is None:
            self._user_position = None
            self._user_ratio = None
            return
        self._remember_position(QPoint(point), self.parentWidget())
        self.reposition()

    def user_position(self):
        return QPoint(self._user_position) if self._user_position is not None else None

    def clear_user_position(self):
        self._user_position = None
        self._user_ratio = None
        self.reposition()

    # ---------------------------------------------------------------- 聚焦显隐
    def is_focused(self):
        return self._focused

    def set_focused(self, focused, *, animate=True):
        """只在聚焦视图显示：失焦收起浮层并淡出，聚焦淡入。

        收起时屏蔽 ``selection_toggled``：视图要记住失焦前的裁剪模式，不能因为
        工具条隐藏就被宿主关掉。
        """
        focused = bool(focused)
        self._focused = focused
        if focused:
            self._stop_fade()
            if self._can_show():
                self._host_suspended = False
                self._suspended_panels = (False, False)
                if not self.isVisible():
                    self.show()
                self.reposition()
                self._fade_to(1.0, animate=animate, hide_after=False)
            else:
                # 所属视图 / 宿主窗口此刻不可见，或有别的顶层窗口在前：只记状态，
                # 不让浮窗凭空飘在屏幕上；稍后再按当时的状态同步一次。
                self.setWindowOpacity(1.0)
                if self._layer_blocked():
                    # 别的顶层窗口在前：立即收起，不能等下一拍。
                    self._suspend()
                else:
                    self._suspended_panels = (False, False)
                self._schedule_visibility_sync()
            return
        blocker = QSignalBlocker(self.selection_button)
        self.close_rotation_panel(commit=False)
        self._set_selection_panel_visible(False)
        self.selection_button.setChecked(False)
        del blocker
        self._fade_to(0.0, animate=animate, hide_after=True)
        self._schedule_hide_guard()

    def _host_window(self):
        """浮窗所属的宿主顶层窗口（主窗口，或它自己的对话框）。"""
        parent = self.parentWidget()
        return parent.window() if parent is not None else None

    def _layer_blocked(self):
        """别的顶层窗口（对话框）此刻是否在前：浮窗与面板必须让位。"""
        return layer_blocked(self._host_window())

    def _can_show(self):
        """浮窗此刻能不能显示：所属视图、宿主顶层窗口、模态对话框与其它顶层窗口。"""
        parent = self.parentWidget()
        if parent is None or not parent.isVisible():
            return False
        window = parent.window()
        if window is None or not window.isVisible() or window.isMinimized():
            return False
        # 模态对话框与宿主名下可见的其它顶层窗口都会压在浮窗上面：必须让位。
        # 弹出菜单（Qt.Popup）不算：右键菜单开着时工具条必须留在原处。
        return not layer_blocked(window)

    def raise_if_clear(self):
        """只在浮窗此刻能显示时把它提到最前：有别的顶层窗口在前时不让位。"""
        if self._can_show():
            self.raise_()

    def _fade_to(self, opacity, *, animate=True, hide_after=False):
        self._stop_fade()
        self._fade_hide_after = bool(hide_after)
        if not animate:
            self.setWindowOpacity(float(opacity))
            if hide_after:
                self._hide_quietly()
            return
        # 原生 windowOpacity：整窗透明合成，3D OpenGL 画布上也能真透明淡入淡出。
        animation = QPropertyAnimation(self, b"windowOpacity", self)
        animation.setDuration(self.FADE_DURATION_MS)
        animation.setEasingCurve(QEasingCurve.OutCubic)
        animation.setStartValue(float(self.windowOpacity()))
        animation.setEndValue(float(opacity))
        animation.finished.connect(self._finish_fade)
        self._fade_animation = animation
        animation.start()

    def _stop_fade(self):
        animation = self._fade_animation
        self._fade_animation = None
        if animation is not None:
            try:
                animation.stop()
            except Exception:
                pass

    def _finish_fade(self):
        hide_after = self._fade_hide_after
        self._fade_hide_after = False
        self._fade_animation = None
        if hide_after:
            self._hide_quietly()
        else:
            # 稳态必须完全不透明（离屏平台上 windowOpacity 可能不生效）。
            self.setWindowOpacity(1.0)
        if self._relayout_pending:
            # 淡入淡出期间攒下的状态变更：动画落定后一次性重排。
            self._relayout_pending = False
            self.reposition()

    def _hide_quietly(self):
        blocker = QSignalBlocker(self.selection_button)
        # 走 suspend 分支：这里只收浮窗本身，不改次级面板与勾选状态。
        self._suspending = True
        try:
            self.hide()
        finally:
            self._suspending = False
        del blocker

    # ---------------------------------------------------- 宿主生命周期与跟随
    def _default_local_position(self, parent):
        """默认停靠：视图右上角（紧凑布局贴到顶）。"""
        return QPoint(
            max(0, parent.width() - self.width() - 12),
            2 if self._compact else 12,
        )

    def _follow_parent(self):
        """所属视图 / 宿主窗口移动：只把浮窗贴回视图，不重排内容。"""
        parent = self.parentWidget()
        if parent is None or not self.isVisible():
            return
        if self._user_position is not None:
            self._user_position = self._rescaled_user_position(parent)
            local = self._user_position
        else:
            local = self._default_local_position(parent)
        self.move(parent.mapToGlobal(local))
        self._reposition_panels()

    def _sync_visibility(self):
        """宿主 / 视图 / 模态对话框的显隐变化：浮窗跟着显隐，不改聚焦状态。"""
        if not self._can_show():
            self._suspend()
            return
        if self._focused:
            self._resume()
            return
        # 失焦但宿主可见：工具条保持收起；只把之前因宿主不可见而收起的面板放回去。
        # 不能在这里无差别收面板——宿主或用户可能刚重新打开旋钮 / 次级栏，
        # 面板的 hideEvent 会取消正在进行的拖动。
        if self._host_suspended:
            self._host_suspended = False
            self._restore_panels()

    def _schedule_visibility_sync(self):
        """聚焦时宿主恰好不可见：下一拍与稍后再各同步一次。

        模态对话框关闭、视图挂回网格这类变化不一定再发一次事件；这里补两次
        复查，避免「该显示却一直没显示」。
        """
        defer(self, 0, self._sync_visibility)
        defer(self, 250, self._sync_visibility)

    def _schedule_hide_guard(self):
        """淡出动画靠事件循环推进；窗口被遮挡时定时器会被节流，这里补一个兜底。"""
        defer(self, self.FADE_DURATION_MS + 150, self._hide_if_still_blurred)

    def _hide_if_still_blurred(self):
        if self._focused or not self.isVisible():
            return
        self._stop_fade()
        self._hide_quietly()

    def _suspend(self):
        """暂时收起浮窗与次级面板（宿主最小化、视图隐藏、对话框在前）。"""
        self._stop_fade()
        if not self._host_suspended:
            self._host_suspended = True
            self._suspended_panels = (
                self.selection_panel.isVisible(),
                self.rotation_panel.isVisible(),
            )
        if self.isVisible():
            self._hide_quietly()
        self.selection_panel.hide()
        if foreign_windows(self._host_window()):
            # 非模态对话框在前：只收起旋钮，不提交输入框里没写完的角度。
            self.rotation_panel.dismiss()
        else:
            self.rotation_panel.hide()

    def _defer_panels(self, *, selection=None, rotation=None):
        """此刻不能让位展开面板：记下想展开的面板，等宿主回到前台再展开。"""
        if not self._host_suspended:
            self._host_suspended = True
            self._suspended_panels = (
                self.selection_panel.isVisible(),
                self.rotation_panel.isVisible(),
            )
        current_selection, current_rotation = self._suspended_panels
        self._suspended_panels = (
            current_selection if selection is None else bool(selection),
            current_rotation if rotation is None else bool(rotation),
        )
        self._suspend()

    def _resume(self):
        """宿主恢复可见且视图聚焦：浮窗贴回视图，之前展开的次级面板原样重开。"""
        self._host_suspended = False
        if not self.isVisible():
            self.show()
        if self._fade_animation is None:
            self.setWindowOpacity(1.0)
        self.reposition()
        self._restore_panels()

    def _restore_panels(self):
        """把宿主不可见期间收起的次级面板按记录放回去。"""
        selection, rotation = self._suspended_panels
        self._suspended_panels = (False, False)
        if selection:
            self._set_selection_panel_visible(True)
        if rotation:
            self.show_rotation_panel()

    # ---------------------------------------------------------------- 状态存取
    def _state_buttons(self):
        """按属性名索引按钮：预设按钮用 preset_buttons 自己的键。"""
        buttons = {
            "crop_button": self.crop_button,
            "erase_button": self.erase_button,
            "export_button": self.export_button,
            "selection_button": self.selection_button,
            "rotation_button": self.rotation_button,
            "switch_axes": self.switch_axes,
            "switch_flip": self.switch_flip,
            "focus_button": self.focus_button,
            "reset_button": self.reset_button,
        }
        buttons.update(self.preset_buttons)
        return buttons

    def capture_state(self):
        """失焦前记住：位置、每个按钮的勾选与可用状态、两个浮层是否展开。"""
        return {
            "position": self.user_position(),
            # 位置占视图宽高的比例：视图尺寸变了（放大 / 缩小）时按它换算，不按旧像素。
            "position_ratio": self._user_ratio,
            "buttons": {
                name: {
                    "checked": bool(button.isChecked()),
                    "enabled": bool(button.isEnabled()),
                }
                for name, button in self._state_buttons().items()
            },
            # 挂起期间面板是收着的：按「宿主回到前台后会展开」的状态记。
            "selection_panel": bool(
                self.selection_panel.isVisible()
                or (self._host_suspended and self._suspended_panels[0])
            ),
            "rotation_panel": bool(
                self.rotation_panel.isVisible()
                or (self._host_suspended and self._suspended_panels[1])
            ),
        }

    def restore_state(self, state, *, reopen_panels=True):
        """聚焦时恢复：全程屏蔽信号，浮层按记忆重开。

        按钮的勾选与可用状态原样写回，但都由 ``QSignalBlocker`` 挡住，
        宿主不会收到任何信号；浮层的展开与否单独记忆。
        """
        state = state or {}
        position = state.get("position")
        if position is None:
            self._user_position = None
            self._user_ratio = None
        else:
            # 没有比例的旧存档按当前视图尺寸记：位置先按当前视图解释，之后再随尺寸换算。
            self._remember_position(QPoint(position), self.parentWidget())
            saved_ratio = state.get("position_ratio")
            if self._valid_ratio(saved_ratio):
                self._user_ratio = (float(saved_ratio[0]), float(saved_ratio[1]))
        saved = state.get("buttons") or {}
        buttons = self._state_buttons()
        blockers = []
        try:
            for name, button in buttons.items():
                entry = saved.get(name)
                if entry is None:
                    # 兼容早期用 "preset:3d" 这类前缀记预设按钮的存档。
                    entry = saved.get(f"preset:{name}")
                if not isinstance(entry, dict):
                    continue
                blockers.append(QSignalBlocker(button))
                if button.isCheckable():
                    button.setChecked(bool(entry.get("checked", button.isChecked())))
                if "enabled" in entry:
                    button.setEnabled(bool(entry["enabled"]))
        finally:
            del blockers
        # 专注画布的图标随勾选状态走，这里手动同步一次。
        self._on_focus_toggled(self.focus_button.isChecked())
        # 框选次级栏：勾选与展开是两件事，按记忆分别恢复。
        blocker = QSignalBlocker(self.selection_button)
        try:
            reopen_selection = bool(state.get("selection_panel"))
            if reopen_panels and (reopen_selection or self.selection_button.isChecked()):
                self.selection_button.setChecked(True)
                self._set_selection_panel_visible(True)
            else:
                self._set_selection_panel_visible(False)
        finally:
            del blocker
        # Z 旋钮面板：开合状态由面板可见性决定，按钮勾选跟着面板走。
        if reopen_panels and state.get("rotation_panel"):
            self.show_rotation_panel()
        else:
            self.close_rotation_panel(commit=False)
        self.reposition()

    def eventFilter(self, watched, event):
        try:
            return self._event_filter(watched, event)
        except RuntimeError:
            # 应用级过滤器：事件投递期间本浮窗可能已被销毁；虚函数里未捕获的异常
            # 会被 PyQt5 转成 qFatal 中止进程。
            return False

    def _event_filter(self, watched, event):
        event_type = event.type()
        if event_type == QEvent.Show and watched.objectName() == "crop_popup":
            defer(self, 0, self.reposition)
            return super().eventFilter(watched, event)
        if watched is self:
            if event_type == QEvent.ParentChange:
                # 换父控件后宿主顶层窗口可能变了：下一拍按新的层级重新同步显隐。
                defer(self, 0, self._sync_visibility)
            return super().eventFilter(watched, event)
        parent = self.parentWidget()
        if watched is parent:
            if event_type == QEvent.Resize:
                # 所属视图真的缩放了才重新夹紧：父控件在子控件渲染期间也会发一次
                # Resize（尺寸未变），那时重排内容没有意义。
                if self._parent_size_changed(watched):
                    self.reposition()
                return False
            if event_type == QEvent.Move:
                self._follow_parent()
                return False
            if event_type in (QEvent.Show, QEvent.Hide, QEvent.WindowStateChange):
                self._sync_visibility()
                return False
        # 宿主顶层窗口每次现取：渲染栈是先建的，构造时它自己还是顶层，
        # 缓存下来的话主窗口移动时浮窗就收不到 Move 事件。
        window = parent.window() if parent is not None else None
        if window is not None and window is not parent and watched is window:
            if event_type in (QEvent.Move, QEvent.Resize):
                self._follow_parent()
                return False
            if event_type in (QEvent.Show, QEvent.Hide, QEvent.WindowStateChange):
                self._sync_visibility()
                return False
        if (
            is_layer_event(watched, event) and not is_layer_window(watched)
        ) or (
            event_type in (QEvent.Show, QEvent.Hide)
            and isinstance(watched, QWidget)
            and watched.isModal()
        ):
            # 顶层窗口开关或激活（含模态与非模态对话框）：Qt.Tool 浮窗在 Windows 上会压在
            # 它上面，下一拍按最新层级重新同步——有对话框在前就收起。
            defer(self, 0, self._sync_visibility)
        return super().eventFilter(watched, event)

    def _on_rotation_angle_presented(self, angle):
        text = f"{float(angle):.2f}".rstrip("0").rstrip(".")
        text = text.replace("-", "−")
        self.rotation_button.setToolTip(f"Kx–Ky 平面旋转 {text}°")
        self._sync_rotation_button()

    def _sync_rotation_button(self):
        blocker = QSignalBlocker(self.rotation_button)
        self.rotation_button.setChecked(self.rotation_panel.isVisible())
        del blocker

    def _on_rotation_panel_closed(self):
        self._sync_rotation_button()
        if not QApplication.mouseButtons() & Qt.LeftButton:
            return
        local = self.rotation_button.mapFromGlobal(QCursor.pos())
        if self.rotation_button.rect().contains(local):
            self._suppress_rotation_click = True

    def paintEvent(self, _event):
        # 顶层透明浮窗：不擦底、不遮罩，直接画抗锯齿圆角；四角保持逐像素透明。
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        rect = QRectF(self.rect()).adjusted(0.5, 0.5, -0.5, -0.5)
        painter.setPen(QPen(QColor(theme.BORDER_HEX), 1))
        painter.setBrush(QColor(theme.BG_2))
        painter.drawRoundedRect(rect, self.CORNER_RADIUS, self.CORNER_RADIUS)

    def hideEvent(self, event):
        if not self._suspending:
            self.close_rotation_panel(commit=False)
            self.close_selection_panel()
            # selection_panel 是独立浮窗（父控件的子窗口），不随 overlay 隐藏。
            self.selection_panel.hide()
        super().hideEvent(event)

    @staticmethod
    def _configure_button(button, name, icon):
        button.setProperty("compactIconButton", True)
        button.setText("")
        button.setAccessibleName(name)
        button.setToolTip(name)
        if icon is not None:
            theme.set_button_icon(button, icon, 16)
        button.setIconSize(QSize(16, 16))
        button.setFixedSize(28, 26)
        button.setCursor(Qt.PointingHandCursor)
        button.setFocusPolicy(Qt.StrongFocus)
        theme.style_push_button(button, "quiet")

    def _separator(self):
        line = QFrame()
        line.setFixedSize(18, 1)
        line.setStyleSheet(f"background-color: {theme.BORDER_HEX}; border: none;")
        self._separators.append(line)
        return line

    def _select_preset(self, preset):
        if preset != "3d":
            self.slice_requested.emit(preset)
            return
        if self._return_active and not self._3d_active:
            self.return_3d_requested.emit()
            return
        self.preset_buttons["3d"].setChecked(True)
        self.view_preset_requested.emit(preset)

    def _on_focus_toggled(self, checked):
        name = "ic_fluent_full_screen_minimize_regular" if checked else "ic_fluent_full_screen_maximize_regular"
        theme.set_button_icon(self.focus_button, name, 16)
        self.focus_button.setToolTip("恢复多视图" if checked else "专注画布：放大当前视图为唯一视图")

    def set_focus_mode(self, checked):
        self.focus_button.blockSignals(True)
        self.focus_button.setChecked(bool(checked))
        self.focus_button.blockSignals(False)
        self._on_focus_toggled(bool(checked))

    def set_focus_available(self, available):
        """专注画布只在多视图下有意义：单一视图时整颗按钮连同分隔线一起收起。"""
        available = bool(available)
        if available == self._focus_available:
            return
        self._focus_available = available
        self.focus_button.setVisible(available)
        self._focus_separator.setVisible(available)
        self.reposition()

    def set_3d_active(self, active):
        self._3d_active = bool(active)
        if active:
            self._return_active = False
        self.reset_button.setEnabled(self._3d_active)
        for button in self.preset_buttons.values():
            button.setEnabled(self._3d_active)
        self.reposition()

    def set_return_active(self, active):
        self._return_active = bool(active)
        self.preset_buttons["3d"].setEnabled(self._3d_active or self._return_active)
        self.reposition()

    def reposition(self):
        """按所属视图的尺寸重排工具条并落位。

        判定只取决于当前状态：先把间距、按钮高度与各组可见性归一到「完整基准态」
        再测量，不吃上一轮遗留的尺寸——否则同一尺寸连着调用两次会得出不同长度，
        聚焦切换时工具条就会来回伸缩。
        """
        parent = self.parentWidget()
        if parent is None or parent.width() <= 1 or parent.height() <= 1:
            return
        self._relayout_pending = False
        if self._defer_relayout():
            # 淡入淡出期间不改长度：只把浮窗贴回视图，攒到动画结束再一次性落定。
            self._place(parent)
            return
        self._relayout(parent)
        self._place(parent)

    def _defer_relayout(self):
        """淡入淡出期间不改可见长度：状态变更攒到动画结束再一次性落定。"""
        if self._fade_animation is None or not self.isVisible():
            return False
        self._relayout_pending = True
        if not self._relayout_guard_armed:
            self._relayout_guard_armed = True
            # 窗口被遮挡时动画会被节流：补一个兜底，别让攒下的重排一直挂着。
            defer(self, self.FADE_DURATION_MS + 150, self._flush_pending_relayout)
        return True

    def _flush_pending_relayout(self):
        """兜底落定：动画没按时结束也把攒下的重排做完（绕过延后，直接重排）。"""
        self._relayout_guard_armed = False
        if not self._relayout_pending:
            return
        self._relayout_pending = False
        parent = self.parentWidget()
        if parent is None or parent.width() <= 1 or parent.height() <= 1:
            return
        self._relayout(parent)
        self._place(parent)

    def _own_path_button(self):
        """路径选点按钮全局一份、每次激活改挂到新视图：不是自己的就不能算进布局。"""
        button = getattr(self, "path_button", None)
        if button is not None and button.parentWidget() is not self:
            return None
        return button

    def _density_buttons(self):
        buttons = [
            *self.preset_buttons.values(),
            self.reset_button,
            self.switch_axes,
            self.switch_flip,
            self.rotation_button,
            self.selection_button,
            self.crop_button,
            self.erase_button,
            self.export_button,
            self.focus_button,
        ]
        path_button = self._own_path_button()
        if path_button is not None:
            buttons.append(path_button)
        return buttons

    def _apply_density(self, compact):
        """整套密度：间距、边距、按钮高度与分隔线按同一口径一次设齐。"""
        padding = self.PADDING
        layout = self.layout()
        layout.setSpacing(0 if compact else 4)
        self._view_layout.setSpacing(0 if compact else 4)
        layout.setContentsMargins(
            padding, 2 if compact else padding, padding, 2 if compact else padding
        )
        for button in self._density_buttons():
            button.setFixedHeight(22 if compact else 26)
        for separator in self._separators:
            separator.setVisible(not compact)

    def _measure(self, layout):
        """按当前控件状态重算布局尺寸，不吃 Qt 缓存的旧 sizeHint。

        嵌套布局（视图控件组、预设按钮组）的缓存尺寸会落后一拍：只刷新外层时，
        外层 sizeHint 会把内层的旧值算进去，工具条就比实际长出一截。两遍刷新读到稳定。
        """
        nested = (self._view_layout, self.preset_container.layout())
        for _ in range(2):
            for item in nested:
                if item is not None:
                    item.invalidate()
                    item.activate()
            layout.invalidate()
            layout.activate()

    def _set_presets_visible(self, container_visible):
        """预设按钮组：三维页四颗全开，返回来源页只留 3D；容器可以整组收起。"""
        for key, button in self.preset_buttons.items():
            button.setVisible(self._3d_active or (key == "3d" and self._return_active))
        self.preset_container.setVisible(bool(container_visible))

    def _relayout(self, parent):
        """先归一到完整基准态再测量；放不下先压紧，压紧后仍放不下才收预设。

        预设按钮组排在压紧之后：收起它要少四个按钮，而「压紧且保留预设」(323) 比
        「完整但收起预设」(328) 还矮 5px——两排网格的单元格通常压紧就能全放下。
        """
        layout = self.layout()
        available = max(0, parent.height() - self.HEIGHT_RESERVE)
        presets_allowed = self._3d_active or self._return_active

        # 1) 完整基准态：所有可变项归一后再测量。
        self._apply_density(compact=False)
        self._set_presets_visible(presets_allowed)
        self.reset_button.setVisible(True)
        self.focus_button.setVisible(self._focus_available)
        self._focus_separator.setVisible(self._focus_available)
        self._measure(layout)
        full_height = layout.sizeHint().height()

        # 2) 先压紧：完整形态放不下就压紧；已经压紧时多容忍一个滞回带。
        compact = full_height > available - (
            self.HYSTERESIS_PX if self._compact else 0
        )
        self._compact = compact
        self._apply_density(compact)
        self.reset_button.setVisible(
            not (compact and not self._3d_active and not self.reset_button.isEnabled())
        )
        self._focus_separator.setVisible(not compact and self._focus_available)
        self._measure(layout)

        # 3) 再收预设：压紧后仍放不下才整组收起；已经显示时多容忍一个滞回带。
        show_presets = presets_allowed and layout.sizeHint().height() <= available + (
            self.HYSTERESIS_PX if self._presets_shown else 0
        )
        self._presets_shown = show_presets
        self._set_presets_visible(show_presets)
        self._measure(layout)

        target = layout.sizeHint()
        # Qt 给顶层窗口设的最小尺寸落后一拍：先清掉再改尺寸，否则会被上一拍的旧值顶住，
        # 窗口就停在比布局高几像素的尺寸上。
        self.setMinimumSize(0, 0)
        self.resize(target)

    def _place(self, parent):
        # 位置记忆是「相对所属视图」的比例：先按当前视图尺寸换算成视图内坐标，
        # 再在最终落位时换成全局坐标。
        if self._user_position is not None:
            self._user_position = self._rescaled_user_position(parent)
            self.move(parent.mapToGlobal(self._user_position))
        else:
            self.move(parent.mapToGlobal(self._default_local_position(parent)))
        if self._layer_blocked():
            # 别的顶层窗口在前：浮窗不能压在它上面，先收起。
            self._suspend()
            return
        self.raise_()
        self._reposition_panels()
