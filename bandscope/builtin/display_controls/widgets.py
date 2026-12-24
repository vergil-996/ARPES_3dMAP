# -*- coding: utf-8 -*-
"""``builtin.display_controls`` 的槽位控件：拆分为相机/色阶/不透明度卡片、底栏区间条与时间轴、旋转工具。"""
from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional

from PyQt5.QtCore import QPoint, QSignalBlocker, QSize, Qt, pyqtSignal
from PyQt5.QtGui import QColor, QPainter
from PyQt5.QtWidgets import QFrame, QHBoxLayout, QLabel, QSizePolicy, QToolButton, QVBoxLayout, QWidget

import bandscope.ui.theme as theme
from bandscope.builtin.display_controls.state import (
    DisplayControlsService,
    RotationController,
)
from bandscope.builtin.display_controls.axis_interval_bar import AxisIntervalControl
from bandscope.builtin.display_controls.axis_interval_controller import AxisIntervalController, IntervalEditMode
from bandscope.builtin.display_controls.camera_view_controls import CameraViewPanel
from bandscope.builtin.display_controls.colormap_selector import OutputColormapSelector
from bandscope.builtin.display_controls.levels_controls import ColormapRangeEditor, LevelsEditor
from bandscope.builtin.display_controls.rotation_dial import RotationDial, RotationDialPanel
from bandscope.builtin.display_controls.timeline_bar import TimelineBar
from bandscope.contracts.services import CORE_CANVAS, CORE_WORKSPACE
from bandscope.core.camera_pose import CameraPose
from bandscope.rendering.color_mapping import DEFAULT_COLORMAP
from bandscope.ui.control_page_base import CardGroup
from bandscope.ui.opacity_curve_editor import OpacityCurveEditor
from bandscope.ui.ui_controls import ActionButton


def _bind_listener(service: Any, callback: Callable[[str, Dict[str, Any]], None]) -> Callable[[], None]:
    if service is None:
        return lambda: None
    try:
        service.add_listener(callback)
    except Exception:
        return lambda: None
    state = {"removed": False}

    def cleanup() -> None:
        if state["removed"]:
            return
        state["removed"] = True
        try:
            service.remove_listener(callback)
        except Exception:
            pass

    return cleanup


#: 比例守卫禁用旋转时的 1.x 提示（与数据插件公开同步的文案一致）。
ROTATION_DISABLED_REASON = (
    "X 与 Y 的单位不同，或两者被拉成不同绘制比例：旋转后的图形会变形，已禁用。"
)


def rotation_tooltip(angle: Any) -> str:
    """1.x 旋转按钮/底栏输入框共用提示文案："Kx–Ky 平面旋转 X°"。"""

    try:
        value = float(angle)
    except (TypeError, ValueError):
        value = 0.0
    text = f"{value:.2f}".rstrip("0").rstrip(".")
    if text in ("", "-0"):
        text = "0"
    text = text.replace("-", "−")
    return f"Kx–Ky 平面旋转 {text}°"


def _resolve_ctx_service(ctx: Any, service_id: str) -> Any:
    if ctx is None:
        return None
    try:
        getter = getattr(ctx, "get_service", None)
        if callable(getter):
            return getter(service_id, required=False)
    except Exception:
        return None
    return None


def _active_view_id(ctx: Any, service: Any = None) -> str:
    workspace = _resolve_ctx_service(ctx, CORE_WORKSPACE)
    if workspace is not None:
        try:
            view = workspace.active_view()
        except Exception:
            view = None
        view_id = str(getattr(view, "view_id", "") or "") if view is not None else ""
        if view_id:
            return view_id
    if service is not None:
        try:
            return str(service.active_view_id or "")
        except Exception:
            return ""
    return ""


def _configure_toolbar_button(button: Any, name: str, icon: str) -> None:
    """1.x 悬浮工具栏普通图标按钮：28×26、icon 16、quiet 样式。"""

    button.setProperty("compactIconButton", True)
    button.setText("")
    button.setAccessibleName(name)
    button.setToolTip(name)
    if icon:
        theme.set_button_icon(button, icon, 16)
    button.setIconSize(QSize(16, 16))
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    button.setFocusPolicy(Qt.StrongFocus)
    theme.style_push_button(button, "quiet")


#: 色阶/色带/不透明度控件相对卡片左右边界的缩进（对齐 1.x 约 229 px 滑块块宽，随右栏伸缩）。
SLIDER_BLOCK_HORIZONTAL_INSET = 20


def _add_inset_widget(
    layout: QVBoxLayout,
    widget: QWidget,
    inset: int = SLIDER_BLOCK_HORIZONTAL_INSET,
) -> None:
    row = QHBoxLayout()
    row.setContentsMargins(int(inset), 0, int(inset), 0)
    row.setSpacing(0)
    row.addWidget(widget)
    layout.addLayout(row)


def _make_card(parent: Optional[QWidget], object_name: str, title: str):
    frame = QFrame(parent)
    frame.setObjectName(object_name)
    layout = QVBoxLayout(frame)
    layout.setContentsMargins(0, 0, 0, 0)
    layout.setSpacing(6)
    label = QLabel(title, frame)
    label.setObjectName(f"{object_name}_title")
    label.setStyleSheet(theme.field_label_qss())
    layout.addWidget(label)
    return frame, layout


class CameraCard(QFrame):
    """``anchor:card.camera``：三维视角姿态输入卡片。"""

    pose_changed = pyqtSignal(object, str)

    def __init__(self, parent: Optional[QWidget] = None, *, service: Optional[Any] = None) -> None:
        super().__init__(parent)
        self.setObjectName("display_card_camera")
        self._service = service
        self._view_id = ""
        self._syncing = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.card_group = CardGroup("视角", self)
        layout.addWidget(self.card_group)
        self.panel = CameraViewPanel(self.card_group)
        self.card_group.body.addWidget(self.panel, 0, Qt.AlignHCenter)
        self.panel.pose_committed.connect(self._on_pose_committed)
        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        initial_view = ""
        if service is not None:
            try:
                initial_view = service.active_view_id or ""
            except Exception:
                initial_view = ""
        self.bind_view(initial_view)

    def bind_view(self, view_id: str) -> None:
        self._view_id = str(view_id or "")
        if self._service is None:
            return
        try:
            self._apply_pose(self._service.camera_pose(self._view_id))
        except Exception:
            pass

    def _apply_pose(self, pose: Mapping[str, Any]) -> None:
        self._syncing = True
        try:
            self.panel.sync_pose(
                CameraPose(
                    float(pose.get("azimuth", 0.0)),
                    float(pose.get("elevation", 0.0)),
                    float(pose.get("roll", 0.0)),
                    float(pose.get("distance", 1.0)),
                ),
                force=True,
            )
        finally:
            self._syncing = False

    def _on_pose_committed(self, pose: Any, field: str) -> None:
        if self._syncing or self._service is None:
            return
        payload = {
            "azimuth": getattr(pose, "azimuth", None),
            "elevation": getattr(pose, "elevation", None),
            "roll": getattr(pose, "roll", None),
            "distance": getattr(pose, "distance", None),
        }
        try:
            self._service.set_camera_pose(self._view_id, payload, field=str(field or ""))
        except Exception:
            return
        self.pose_changed.emit(pose, str(field or ""))

    def edit_field(self, field: str, value: float) -> None:
        """测试/程序化提交某个相机字段，走与用户编辑相同的信号路径。"""

        box = self.panel._boxes[field]
        box.setValue(float(value))

    def current_pose(self) -> CameraPose:
        return self.panel.current_pose()

    def _on_state(self, event: str, payload: Mapping[str, Any]) -> None:
        if event == "active_changed":
            self.bind_view(str(payload.get("view_id") or ""))
        elif event == "camera_changed" and str(payload.get("view_id") or "") == self._view_id:
            if self._service is None:
                return
            try:
                self._apply_pose(self._service.camera_pose(self._view_id))
            except Exception:
                pass


class LevelsCard(QFrame):
    """``anchor:card.levels``：累计直方图输入色阶 + 输出色带与色带截断。"""

    style_changed = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None, *, service: Optional[Any] = None) -> None:
        super().__init__(parent)
        self.setObjectName("display_card_levels")
        self._service = service
        self._page_id = ""
        self._syncing = False
        self._dragging = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.card_group = CardGroup("色阶", self)
        layout.addWidget(self.card_group)
        body = self.card_group.body
        input_label = QLabel("输入色阶 · 累计直方图", self.card_group)
        input_label.setObjectName("display_levels_histogram_label")
        input_label.setStyleSheet(theme.field_label_qss())
        body.addWidget(input_label)
        self.levels_editor = LevelsEditor(self.card_group)
        _add_inset_widget(body, self.levels_editor)
        self.colormap_selector = OutputColormapSelector(self.card_group)
        _add_inset_widget(body, self.colormap_selector)
        self.colormap_range_editor = ColormapRangeEditor(self.get_selected_cmap(), self.card_group)
        _add_inset_widget(body, self.colormap_range_editor)
        self._levels_tooltip = self.levels_editor.toolTip()
        self._range_tooltip = self.colormap_range_editor.toolTip()
        for slider in (
            self.levels_editor.black,
            self.levels_editor.gray,
            self.levels_editor.white,
        ):
            slider.valueChanged.connect(self._on_levels_changed)
            slider.sliderPressed.connect(self._on_slider_pressed)
            slider.sliderReleased.connect(self._on_slider_released)
        self.colormap_selector.colormap_changed.connect(self._on_colormap_selected)
        for slider in (self.colormap_range_editor.cmap_low, self.colormap_range_editor.cmap_high):
            slider.valueChanged.connect(self._on_range_changed)
            slider.sliderPressed.connect(self._on_slider_pressed)
            slider.sliderReleased.connect(self._on_slider_released)
        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        initial_page = ""
        if service is not None:
            try:
                initial_page = service.active_page_id or ""
            except Exception:
                initial_page = ""
        self.bind_page(initial_page)

    def get_selected_cmap(self) -> str:
        return str(self.colormap_selector.current_colormap() or DEFAULT_COLORMAP)

    def get_colormap_range(self):
        return self.colormap_range_editor.get_range()

    def bind_page(self, page_id: str) -> None:
        self._page_id = str(page_id or "")
        self.sync_from_state()

    def sync_from_state(self) -> None:
        if self._service is None:
            return
        try:
            style = self._service.display_style(self._page_id)
            colormap = self._service.colormap(self._page_id)
        except Exception:
            return
        target = None
        try:
            target = self._service.display_target(self._page_id)
        except Exception:
            target = None
        self._apply_style(style, colormap, target)
        try:
            hist = self._service.histogram(self._page_id)
        except Exception:
            hist = None
        if isinstance(hist, Mapping):
            self.set_statistics(hist)

    def _apply_target_state(self, target: Any) -> None:
        if target is None:
            self.levels_editor.setEnabled(True)
            self.colormap_range_editor.setEnabled(True)
            self.levels_editor.setToolTip(self._levels_tooltip)
            self.colormap_range_editor.setToolTip(self._range_tooltip)
            return
        editable = bool(getattr(target, "editable", True))
        self.levels_editor.setEnabled(editable)
        self.colormap_range_editor.setEnabled(editable)
        mixed = set(getattr(target, "mixed", ()) or ())
        self.levels_editor.setToolTip(
            "多值：调整后写入全部选中段"
            if mixed & {"black", "gray", "white"}
            else "当前选中段的共同值"
        )
        self.colormap_range_editor.setToolTip(
            "多值：调整后写入全部选中段"
            if mixed & {"colormap_start", "colormap_end"}
            else "当前选中段的共同值"
        )

    def _apply_style(self, style: Mapping[str, Any], colormap: str, target: Any = None) -> None:
        self._syncing = True
        widgets = (
            self.levels_editor.black,
            self.levels_editor.gray,
            self.levels_editor.white,
            self.colormap_range_editor.cmap_low,
            self.colormap_range_editor.cmap_high,
        )
        blockers = [QSignalBlocker(widget) for widget in widgets]
        try:
            levels = tuple(style.get("levels", (0.0, 50.0, 100.0)))
            if len(levels) != 3:
                levels = (0.0, 50.0, 100.0)
            for slider, value in zip(
                (self.levels_editor.black, self.levels_editor.gray, self.levels_editor.white),
                levels,
            ):
                slider.setValue(int(round(float(value))))
            color_range = tuple(style.get("colormap_range", (0.0, 1.0)))
            if len(color_range) != 2:
                color_range = (0.0, 1.0)
            for slider, value in zip(
                (self.colormap_range_editor.cmap_low, self.colormap_range_editor.cmap_high),
                color_range,
            ):
                slider.setValue(int(round(float(value) * 1000.0)))
            self.colormap_selector.set_colormap(str(colormap or DEFAULT_COLORMAP))
            self.colormap_range_editor.set_colormap(self.colormap_selector.current_colormap())
            self.levels_editor.sync_from_proxies()
            self.colormap_range_editor.sync_from_proxies()
            self._apply_target_state(target)
        finally:
            del blockers
            self._syncing = False

    def _on_slider_pressed(self, *_args: Any) -> None:
        if self._syncing:
            return
        self._dragging = True

    def _on_slider_released(self, *_args: Any) -> None:
        if self._syncing or self._service is None:
            return
        self._dragging = False
        sender = self.sender()
        level_sliders = (
            self.levels_editor.black,
            self.levels_editor.gray,
            self.levels_editor.white,
        )
        range_sliders = (
            self.colormap_range_editor.cmap_low,
            self.colormap_range_editor.cmap_high,
        )
        if sender in level_sliders or sender is None:
            self._commit_levels()
        if sender in range_sliders or sender is None:
            self._commit_range()

    def _commit_levels(self) -> None:
        if self._service is None:
            return
        try:
            self._service.set_levels(
                self._page_id,
                self.levels_editor.black.value(),
                self.levels_editor.gray.value(),
                self.levels_editor.white.value(),
                quality="exact",
                cause="levels_commit",
                display_only=True,
            )
        except Exception:
            pass

    def _commit_range(self) -> None:
        if self._service is None:
            return
        low, high = self.colormap_range_editor.get_range()
        try:
            self._service.set_colormap_range(
                self._page_id,
                low,
                high,
                quality="exact",
                cause="colormap_range",
                display_only=True,
            )
        except Exception:
            pass

    def _on_levels_changed(self, *_args: Any) -> None:
        if self._syncing or self._service is None:
            return
        dragging = bool(self._dragging)
        try:
            self._service.set_levels(
                self._page_id,
                self.levels_editor.black.value(),
                self.levels_editor.gray.value(),
                self.levels_editor.white.value(),
                quality="preview" if dragging else "exact",
                cause="levels_drag" if dragging else "levels_commit",
                display_only=True,
            )
        except Exception:
            return
        self.style_changed.emit()

    def _on_colormap_selected(self, name: str) -> None:
        if self._syncing:
            return
        self.colormap_range_editor.set_colormap(name)
        if self._service is not None:
            try:
                setter = getattr(self._service, "set_colormap_for_all_views", None)
                if callable(setter):
                    setter(
                        name,
                        page_id=self._page_id,
                        quality="exact",
                        cause="colormap",
                        display_only=True,
                    )
                else:
                    self._service.set_colormap(
                        self._page_id,
                        name,
                        quality="exact",
                        cause="colormap",
                        display_only=True,
                    )
            except Exception:
                return
        self.style_changed.emit()

    def _on_range_changed(self, *_args: Any) -> None:
        if self._syncing or self._service is None:
            return
        low, high = self.colormap_range_editor.get_range()
        dragging = bool(self._dragging)
        try:
            self._service.set_colormap_range(
                self._page_id,
                low,
                high,
                quality="preview" if dragging else "exact",
                cause="colormap_range",
                display_only=True,
            )
        except Exception:
            return
        self.style_changed.emit()

    def set_statistics(self, histogram: Any, data_range: Any = None) -> None:
        self.levels_editor.set_statistics(histogram, data_range)

    def refresh_statistics(self, *, snapshot: Any = None, array: Any = None) -> Optional[Dict[str, Any]]:
        if self._service is None:
            return None
        try:
            histogram = (
                self._service.histogram_for_snapshot(snapshot)
                if snapshot is not None
                else self._service.histogram_for_array(array)
            )
        except Exception:
            return None
        self.set_statistics(histogram)
        return histogram

    def _on_state(self, event: str, payload: Mapping[str, Any]) -> None:
        if event == "active_changed":
            self.bind_page(str(payload.get("page_id") or ""))
        elif event == "style_changed" and str(payload.get("page_id") or "") == self._page_id:
            self.sync_from_state()
        elif event == "histogram_changed" and str(payload.get("page_id") or "") == self._page_id:
            hist = payload.get("histogram")
            if isinstance(hist, Mapping):
                self.set_statistics(hist)


class OpacityCard(QFrame):
    """``anchor:card.opacity``：不透明度曲线 PCHIP/直线/阶跃。"""

    value_changed = pyqtSignal()
    value_committed = pyqtSignal()

    def __init__(self, parent: Optional[QWidget] = None, *, service: Optional[Any] = None) -> None:
        super().__init__(parent)
        self.setObjectName("display_card_opacity")
        self._service = service
        self._page_id = ""
        self._syncing = False
        self._preview_pending = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.card_group = CardGroup("不透明度", self)
        layout.addWidget(self.card_group)
        self.opacity_editor = OpacityCurveEditor(self.card_group, show_interpolation=False)
        self.card_group.add_header_widget(self.opacity_editor.interpolation_selector)
        _add_inset_widget(self.card_group.body, self.opacity_editor)
        self.opacity_editor.valueChanged.connect(self._on_value_changed)
        self.opacity_editor.valueCommitted.connect(self._on_value_committed)
        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        initial_page = ""
        if service is not None:
            try:
                initial_page = service.active_page_id or ""
            except Exception:
                initial_page = ""
        self.bind_page(initial_page)

    def bind_page(self, page_id: str) -> None:
        self._page_id = str(page_id or "")
        self._preview_pending = False
        self.sync_from_state()

    def sync_from_state(self) -> None:
        if self._service is None:
            return
        try:
            style = self._service.display_style(self._page_id)
        except Exception:
            return
        self._syncing = True
        try:
            self.opacity_editor.set_opacity(style.get("opacity") or {})
        finally:
            self._syncing = False

    def _opacity_arguments(self):
        try:
            previous = self._service.display_style(self._page_id)["opacity"]
        except Exception:
            return None
        interpolation = self.opacity_editor.interpolation()
        segments = None
        if str(interpolation) == str(previous.get("interpolation", "linear")):
            segments = self.opacity_editor.segments()
        return self.opacity_editor.points(), interpolation, segments

    def _on_value_changed(self) -> None:
        if self._syncing or self._service is None:
            return
        arguments = self._opacity_arguments()
        if arguments is None:
            return
        points, interpolation, segments = arguments
        try:
            self._service.set_opacity_points(
                self._page_id,
                points,
                interpolation=interpolation,
                segments=segments,
                quality="preview",
                cause="opacity_drag",
                display_only=True,
            )
        except Exception:
            return
        self._preview_pending = True
        self.value_changed.emit()

    def _on_value_committed(self) -> None:
        if self._syncing:
            return
        if self._service is not None and self._preview_pending:
            self._preview_pending = False
            arguments = self._opacity_arguments()
            if arguments is not None:
                points, interpolation, segments = arguments
                try:
                    self._service.set_opacity_points(
                        self._page_id,
                        points,
                        interpolation=interpolation,
                        segments=segments,
                        quality="exact",
                        cause="opacity_commit",
                        display_only=True,
                    )
                except Exception:
                    pass
        self.value_committed.emit()

    def _on_state(self, event: str, payload: Mapping[str, Any]) -> None:
        if event == "active_changed":
            self.bind_page(str(payload.get("page_id") or ""))
        elif event == "style_changed" and str(payload.get("page_id") or "") == self._page_id:
            self.sync_from_state()


class AxisIntervalBarWidget(QFrame):
    """``anchor:bottom.axis_interval``：双端区间条、中点浮框与长度输入。"""

    interval_changed = pyqtSignal()
    interval_committed = pyqtSignal()
    lock_changed = pyqtSignal(bool)

    def __init__(self, parent: Optional[QWidget] = None, *, service: Optional[Any] = None) -> None:
        super().__init__(parent)
        self.setObjectName("display_bottom_axis_interval")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.interval_control = AxisIntervalControl(self)
        layout.addWidget(self.interval_control)
        self.controller = AxisIntervalController(self)
        self.controller.attach(
            interval_widget=self.interval_control,
            box_length=self.interval_control.input_length,
        )
        self.controller.intervalChanged.connect(self._on_controller_preview)
        self.controller.intervalCommitted.connect(self._on_controller_commit)
        self.controller.lockChanged.connect(self.lock_changed.emit)
        self._service = service
        self._page_id = ""
        self._space = None
        self._interval = None
        self._cleanup_listener = lambda: None
        self.destroyed.connect(lambda *_args: self._dispose_popups())

    @property
    def interval(self):
        return self.controller.interval

    @property
    def space(self):
        return self.controller.space

    def bind_page(self, page_id: str) -> None:
        self._page_id = str(page_id or "")

    def sync(self, space: Any, interval: Any, enabled: bool = True) -> None:
        if space is None or interval is None or not bool(enabled):
            self._space = None
            self._interval = None
            self.controller.clear()
            self.interval_control.setEnabled(False)
            return
        self._space = space
        self._interval = interval
        self.interval_control.setEnabled(True)
        self.controller.set_mode(IntervalEditMode.FULL)
        self.controller.bind(space, interval)

    def _remember(self) -> None:
        # 页面参数写回的唯一通路是 IntervalBinder；控件这里只更新内存缓存用于回显。
        if self._service is None:
            return
        space = self.controller.space
        interval = self.controller.interval
        if space is None or interval is None:
            return
        try:
            self._service.cache_interval(self._page_id, "axis", space, interval)
        except Exception:
            pass

    def _on_controller_preview(self) -> None:
        self._remember()
        self.interval_changed.emit()

    def _on_controller_commit(self) -> None:
        self._remember()
        self.interval_committed.emit()

    def _dispose_popups(self) -> None:
        try:
            slider = self.interval_control.range_slider
            slider.coordinate_popup.close()
            slider.lock_badge.hide()
        except Exception:
            pass


class TimelineBarWidget(QFrame):
    """``anchor:bottom.timeline``：扫描/时间轴区间、帧滑块与长度输入。"""

    interval_changed = pyqtSignal()
    interval_committed = pyqtSignal()
    frame_changed = pyqtSignal(int)

    def __init__(self, parent: Optional[QWidget] = None, *, service: Optional[Any] = None) -> None:
        super().__init__(parent)
        self.setObjectName("display_bottom_timeline")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.bar = TimelineBar(self)
        layout.addWidget(self.bar)
        self.time_controller = AxisIntervalController(self)
        self.time_controller.attach(
            interval_widget=self.bar.time_interval_control,
            box_length=self.bar.time_interval_control.input_length,
        )
        self.time_controller.intervalChanged.connect(self._on_time_preview)
        self.time_controller.intervalCommitted.connect(self._on_time_commit)
        self.bar.slider_time.valueChanged.connect(self._on_frame_value_changed)
        self._service = service
        self._page_id = ""
        self._space = None
        self._interval = None
        self._switch_flip = False
        self._rotation_angle = 0.0
        self.destroyed.connect(lambda *_args: self._dispose_popups())

    @property
    def slider_time(self):
        return self.bar.slider_time

    @property
    def time_interval_control(self):
        return self.bar.time_interval_control

    @property
    def interval(self):
        return self._interval

    @property
    def space(self):
        return self._space

    def bind_page(self, page_id: str) -> None:
        self._page_id = str(page_id or "")

    def sync(self, space: Any, interval: Any, enabled: bool = True) -> None:
        if space is None or interval is None or not bool(enabled):
            self._space = None
            self._interval = None
            self.time_controller.clear()
            self.bar.set_timeline_visible(False, animate=False)
            self.bar.slider_time.setEnabled(False)
            return
        self._space = space
        self._interval = interval
        self.bar.time_space = space
        self.bar.time_interval = interval
        self.bar.sync_time_interval(space, interval, True)
        self.bar.set_total_frames(int(getattr(space, "sample_count", 0) or 0))
        self.bar.set_timeline_visible(True, animate=False)
        self.bar.slider_time.setEnabled(True)
        self.time_controller.set_mode(IntervalEditMode.FULL)
        self.time_controller.bind(space, interval)

    def _remember(self) -> None:
        # 页面参数写回的唯一通路是 IntervalBinder；控件这里只更新内存缓存用于回显。
        if self._service is None or self._space is None or self._interval is None:
            return
        try:
            self._service.cache_interval(self._page_id, "time", self._space, self._interval)
        except Exception:
            pass

    def _on_time_preview(self) -> None:
        self._remember()
        self.interval_changed.emit()

    def _on_time_commit(self) -> None:
        self._remember()
        self.interval_committed.emit()

    def _on_frame_value_changed(self, value: int) -> None:
        self.time_controller.sync_widgets()
        self._remember()
        self.frame_changed.emit(int(value))
        self.interval_changed.emit()

    # ------------------------------------------------------------------ 共享视图状态导出/恢复
    def _active_view_id(self) -> str:
        return _active_view_id(None, self._service)

    def _active_page_id(self) -> str:
        if self._service is not None:
            try:
                page_id = self._service.active_page_id
            except Exception:
                page_id = None
            if page_id:
                return str(page_id)
        return str(self._page_id or "")

    @staticmethod
    def _clamp_rotation(angle: Any) -> float:
        try:
            value = float(angle)
        except (TypeError, ValueError):
            value = 0.0
        return max(-360.0, min(360.0, round(value, 2)))

    def export_state(self) -> Dict[str, Any]:
        """导出与悬浮工具栏共享的同一份视图状态（翻转/旋转）。"""

        service = self._service
        if service is not None:
            view_id = self._active_view_id()
            try:
                self._switch_flip = bool(service.e_flipped(view_id=view_id or None))
            except Exception:
                pass
            try:
                self._rotation_angle = self._clamp_rotation(
                    service.rotation(view_id).angle
                )
            except Exception:
                pass
        return {
            "switch_flip": bool(self._switch_flip),
            "rotation_angle": float(self._rotation_angle),
        }

    def restore_state(self, state: Mapping[str, Any], *, block_signals: bool = True) -> None:
        """恢复底栏与共享视图状态；同步共享服务但不触发预览/提交写回。"""

        state = state or {}
        self.bar.restore_state(state, block_signals=block_signals)
        if "switch_flip" in state:
            self._switch_flip = bool(state["switch_flip"])
        self._rotation_angle = self._clamp_rotation(state.get("rotation_angle", 0.0))
        service = self._service
        if service is None:
            return
        page_id = self._active_page_id() or None
        view_id = self._active_view_id() or None
        try:
            service.restore_e_flipped(
                bool(self._switch_flip),
                page_id=page_id,
                view_id=view_id,
            )
        except Exception:
            pass
        try:
            service.restore_rotation(view_id, float(self._rotation_angle))
        except Exception:
            pass

    def _dispose_popups(self) -> None:
        try:
            control = self.bar.time_interval_control
            control.range_slider.coordinate_popup.close()
            control.range_slider.lock_badge.hide()
        except Exception:
            pass


class _RotationActionButton(ActionButton):
    """1.x 风格的 Z 轴旋转图标按钮（右下角带 Z 角标）。"""

    def paintEvent(self, event) -> None:  # noqa: N802
        super().paintEvent(event)
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.TextAntialiasing)
            painter.setPen(QColor(theme.ACCENT_ON if self.isChecked() else theme.TEXT_2))
            font = painter.font()
            font.setBold(True)
            font.setPixelSize(9)
            painter.setFont(font)
            painter.drawText(
                self.rect().adjusted(12, 10, -2, -1),
                Qt.AlignRight | Qt.AlignBottom,
                "Z",
            )
        finally:
            painter.end()


class RotationToolWidget(QFrame):
    """``anchor:tool.rotation``：紧凑 ``↻z`` 图标按钮 + 弹出式 ``RotationDialPanel``。"""

    rotation_preview = pyqtSignal(float)
    rotation_committed = pyqtSignal(float)
    angle_presented = pyqtSignal(float)

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        service: Optional[Any] = None,
        view_id: str = "",
    ) -> None:
        super().__init__(parent)
        self.setObjectName("display_tool_rotation")
        self._service = service
        self._view_id = ""
        self._page_id = ""
        self._editor_dirty = False
        self._suppress_commit = False
        self._switching_view = False
        self._panel_open_by_view: Dict[str, bool] = {}
        self._last_request = None
        self._fallback_controller = RotationController(str(view_id or ""))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)

        self.toggle_button = _RotationActionButton(self)
        self.toggle_button.setObjectName("display_rotation_toggle")
        self.toggle_button.setCheckable(True)
        self.toggle_button.setProperty("workspaceChecked", True)
        self.toggle_button.setFixedSize(28, 26)
        self.toggle_button.setProperty("compactIconButton", True)
        self.toggle_button.setAccessibleName("Z 轴旋转")
        self.toggle_button.setToolTip(rotation_tooltip(0.0))
        theme.style_push_button(self.toggle_button, "quiet")
        theme.set_button_icon(self.toggle_button, "ic_fluent_arrow_rotate_clockwise_regular", 16)
        self.toggle_button.setIconSize(QSize(16, 16))
        self.toggle_button.clicked.connect(self.toggle_panel)
        layout.addWidget(self.toggle_button, 0, Qt.AlignHCenter)

        # 顶层透明弹出圆盘；同时保留 dial / edit_rotation / zero_button 直接属性兼容单测。
        self.panel = RotationDialPanel(self)
        self.panel.hide()
        self.dial = self.panel.dial
        self.edit_rotation = self.panel.edit_rotation
        self.zero_button = self.panel.zero_button
        self.zero_button.setObjectName("display_rotation_zero")

        self.dial.angle_changed.connect(self._on_dial_angle)
        self.dial.drag_finished.connect(self._on_drag_finished)
        self.edit_rotation.textChanged.connect(self._on_editor_text_changed)
        self.edit_rotation.editingFinished.connect(self._on_editing_finished)
        self.zero_button.clicked.connect(self.zero_angle)
        self.panel.closed.connect(self._on_panel_closed)
        self.panel.reset_position_requested.connect(self._reset_panel_position)

        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        initial_view = str(view_id or "")
        initial_page = ""
        if service is not None:
            try:
                if not initial_view:
                    initial_view = service.active_view_id or ""
                initial_page = str(service.active_page_id or "")
            except Exception:
                initial_page = ""
        self.bind_view(initial_view, page_id=initial_page)
        self.setFixedSize(28, 26)

    def _sync_toggle_button(self) -> None:
        """1.x 语义：置黑/置白严格对应旋转交互面板展开/收起。"""
        blocker = QSignalBlocker(self.toggle_button)
        self.toggle_button.setChecked(bool(self.panel.isVisible()))
        del blocker

    def _host_layer_blocked(self) -> bool:
        try:
            from bandscope.ui.floating_layer import layer_blocked

            win = self.window()
            owner = win.parentWidget() if win is not None else None
            host = owner.window() if owner is not None else win
            return bool(host is not None and layer_blocked(host))
        except Exception:
            return False

    def _reset_panel_position(self) -> None:
        self.panel.reset_position_near(self.toggle_button)

    def open_panel(self) -> None:
        if not self.isEnabled():
            self._sync_toggle_button()
            return
        if self._view_id:
            self._panel_open_by_view[self._view_id] = True
        if self._host_layer_blocked():
            self._sync_toggle_button()
            return
        self.panel.show_near(self.toggle_button, view_key=self._view_id or None)
        self._sync_toggle_button()

    def close_panel(self, *, commit: bool = True, remember: bool = True) -> None:
        if remember and self._view_id:
            self._panel_open_by_view[self._view_id] = False
        if self.panel.isVisible():
            if commit:
                self.panel.finish_editing()
                self.panel.hide()
            else:
                self._switching_view = not remember
                try:
                    self.panel.dismiss()
                finally:
                    self._switching_view = False
        self._sync_toggle_button()

    def toggle_panel(self) -> None:
        if self.panel.isVisible():
            self.close_panel(commit=True, remember=True)
            return
        self.open_panel()

    def _on_panel_closed(self) -> None:
        if (
            not self._switching_view
            and not self.panel.is_dismissing
            and self._view_id
        ):
            self._panel_open_by_view[self._view_id] = False
        self._sync_toggle_button()

    @property
    def controller(self) -> RotationController:
        if self._service is not None:
            try:
                return self._service.rotation(self._view_id)
            except Exception:
                pass
        return self._fallback_controller

    @property
    def last_request(self) -> Any:
        return self._last_request

    def setEnabled(self, enabled: bool) -> None:  # noqa: N802 - Qt 接口
        super().setEnabled(bool(enabled))
        if not hasattr(self, "toggle_button"):
            return
        if not enabled:
            self.toggle_button.setToolTip(ROTATION_DISABLED_REASON)
            self.edit_rotation.setToolTip(ROTATION_DISABLED_REASON)
            if self.panel.isVisible():
                self.close_panel(commit=False, remember=False)
        else:
            tip = rotation_tooltip(self.current_angle())
            self.toggle_button.setToolTip(tip)
            self.edit_rotation.setToolTip(tip)
        self._note_rotation_availability(bool(enabled))

    def _note_rotation_availability(self, allowed: bool) -> None:
        service = self._service
        note = getattr(service, "note_rotation_availability", None) if service is not None else None
        if callable(note):
            try:
                note(self._view_id, bool(allowed))
            except Exception:
                pass

    def bind_view(self, view_id: str, *, page_id: Optional[str] = None) -> None:
        new_view = str(view_id or "")
        old_view = self._view_id
        new_page = str(page_id or "") if page_id is not None else self._page_id
        if old_view and old_view != new_view:
            # 1.x 切焦记忆：记住旧视图旋转面板开合态，不提交未完成的输入并收起旧面板。
            if self.panel.isVisible():
                self._panel_open_by_view[old_view] = True
            self._switching_view = True
            try:
                self.panel.dismiss()
            finally:
                self._switching_view = False
        elif (
            old_view
            and old_view == new_view
            and page_id is not None
            and self._page_id
            and new_page
            and new_page != self._page_id
        ):
            # 同一视图切换页面：按 1.x on_result_page_activated 收起旋转面板。
            self.close_panel(commit=True, remember=True)
        self._view_id = new_view
        self._page_id = new_page
        self.panel.set_view_key(new_view or None)
        controller = self.controller
        allowed = True
        if self._service is not None:
            try:
                allowed = bool(self._service.rotation_allowed(self._view_id))
            except Exception:
                allowed = True
        self.setEnabled(allowed)
        self._present_angle(controller.angle)
        want_open = bool(
            new_view
            and self._panel_open_by_view.get(new_view, False)
            and self.isEnabled()
        )
        if want_open:
            self.open_panel()
        else:
            if self.panel.isVisible():
                self._switching_view = True
                try:
                    self.panel.dismiss()
                finally:
                    self._switching_view = False
            self._sync_toggle_button()

    def current_angle(self) -> float:
        try:
            angle = float(self.edit_rotation.text().strip())
        except (TypeError, ValueError):
            angle = float(self.edit_rotation.value())
        return max(-360.0, min(360.0, angle))

    def _present_angle(self, angle: float) -> float:
        value = max(-360.0, min(360.0, round(float(angle), 2)))
        blocker = QSignalBlocker(self.edit_rotation)
        self.edit_rotation.setValue(value)
        del blocker
        self.dial.set_angle(value)
        tip = rotation_tooltip(value) if self.isEnabled() else ROTATION_DISABLED_REASON
        self.toggle_button.setToolTip(tip)
        self.edit_rotation.setToolTip(tip)
        self._editor_dirty = False
        self.angle_presented.emit(value)
        return value

    def set_angle(self, angle: float) -> None:
        self._present_angle(angle)

    def _emit_preview(self, angle: float) -> None:
        if self._service is not None:
            try:
                self._service.preview_rotation(self._view_id, angle)
            except Exception:
                pass
        self.rotation_preview.emit(float(angle))

    def _emit_commit(self, angle: float) -> None:
        if self._service is not None:
            try:
                self._last_request = self._service.commit_rotation(self._view_id, angle)
            except Exception:
                self._last_request = None
        self.rotation_committed.emit(float(angle))

    def _on_dial_angle(self, angle: float) -> None:
        self._present_angle(angle)
        self._emit_preview(self.current_angle())

    def _on_drag_finished(self, angle: float) -> None:
        self._present_angle(angle)
        self._emit_commit(self.current_angle())

    def _on_editor_text_changed(self, text: str) -> None:
        try:
            angle = float(str(text).strip())
        except (TypeError, ValueError):
            return
        if not -360.0 <= angle <= 360.0:
            return
        self._editor_dirty = True
        self.dial.set_angle(angle)
        self.angle_presented.emit(angle)
        self._emit_preview(angle)

    def _on_editing_finished(self) -> None:
        if self._suppress_commit:
            return
        self.commit_editor()

    def commit_editor(self) -> None:
        value = self.current_angle()
        self._present_angle(value)
        self._emit_commit(value)

    def finish_editing(self) -> None:
        if self._editor_dirty:
            self.commit_editor()
        else:
            self.edit_rotation.clearFocus()

    def zero_angle(self) -> None:
        self._present_angle(0.0)
        self._emit_commit(0.0)

    def _on_state(self, event: str, payload: Mapping[str, Any]) -> None:
        if event == "active_changed":
            self.bind_view(
                str(payload.get("view_id") or ""),
                page_id=str(payload.get("page_id") or ""),
            )
        elif event == "view_closed":
            closed_view = str(payload.get("view_id") or "")
            if closed_view:
                self._panel_open_by_view.pop(closed_view, None)
                self.panel.forget_view_position(closed_view)
        elif event == "rotation_changed" and str(payload.get("view_id") or "") == self._view_id:
            rejected = bool(payload.get("rejected"))
            # 数值框正在键入时不得用自身预览事件回写格式，避免吞掉小数点/负号输入；
            # 比例守卫拒绝时强制回显为 0。
            if self._editor_dirty and not rejected:
                return
            angle = payload.get("angle")
            if isinstance(angle, (int, float)):
                if rejected:
                    self._editor_dirty = False
                self._present_angle(float(angle))

    def dispose(self) -> None:
        self._suppress_commit = True
        try:
            self.dial.cancel_drag()
        except Exception:
            pass
        try:
            self.panel.hide()
            self.panel.close()
        except Exception:
            pass
        self._cleanup()


class ToolbarResetButton(ActionButton):
    """``anchor:tool.reset``：1.x「重置视角」图标按钮（28×26）。"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        ctx: Any = None,
        service: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("display_tool_reset")
        self._ctx = ctx
        self._service = service
        _configure_toolbar_button(self, "重置视角", "ic_fluent_arrow_reset_regular")
        self.clicked.connect(self._on_clicked)

    def _on_clicked(self, *_args: Any) -> None:
        canvas = _resolve_ctx_service(self._ctx, CORE_CANVAS)
        view_id = _active_view_id(self._ctx, self._service)
        if canvas is None or not view_id:
            return
        reset = getattr(canvas, "reset_view_camera", None)
        if callable(reset):
            try:
                reset(view_id)
            except Exception:
                pass


class ToolbarFlipButton(ActionButton):
    """``anchor:tool.flip``：「图像翻转」，与底栏开关共享 e_flipped 状态。"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        ctx: Any = None,
        service: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("display_tool_flip")
        self._ctx = ctx
        self._service = service
        self._syncing = False
        self.setCheckable(True)
        self.setProperty("workspaceChecked", True)
        _configure_toolbar_button(self, "图像翻转", "ic_fluent_flip_horizontal_regular")
        self.toggled.connect(self._on_toggled)
        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        self.sync_from_service()

    def sync_from_service(self) -> None:
        if self._service is None:
            return
        view_id = _active_view_id(self._ctx, self._service)
        try:
            value = bool(self._service.e_flipped(view_id=view_id or None))
        except Exception:
            value = False
        self._present(value)

    def _present(self, value: bool) -> None:
        self._syncing = True
        try:
            blocker = QSignalBlocker(self)
            self.setChecked(bool(value))
            del blocker
        finally:
            self._syncing = False

    def _on_toggled(self, checked: bool) -> None:
        if self._syncing or self._service is None:
            return
        view_id = _active_view_id(self._ctx, self._service)
        try:
            self._service.set_e_flipped(
                bool(checked), view_id=view_id or None
            )
        except Exception:
            pass

    def _on_state(self, event: str, payload: Mapping[str, Any]) -> None:
        if event in ("active_changed", "e_flipped_changed"):
            self.sync_from_service()


class ToolbarSmoothingButton(ActionButton):
    """``builtin.display_controls:smoothing``：白 / 灰 / 黑三态显示平滑工具按钮。

    浅色主题：白（关闭）→ 灰（柔和）→ 黑（平滑）；
    深色主题：反相（深底透明 → 中灰 → 亮白）。
    不设置 ``buttonKind`` 与 ``checkable``，避免主题刷写或槽位二态记忆覆盖三态视觉。
    """

    _TOOLTIPS = {
        "off": "显示平滑：关闭（硬边）· 点击切换为柔和",
        "soft": "显示平滑：柔和（双线性 / 线性体插值）· 点击切换为平滑",
        "smooth": "显示平滑：平滑（样条 / 精细体插值）· 点击关闭",
    }

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        ctx: Any = None,
        service: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("display_tool_smoothing")
        self._ctx = ctx
        self._service = service
        self._mode = "off"
        self.setCheckable(False)
        self.setProperty("workspaceChecked", True)
        self.setProperty("compactIconButton", True)
        self.setText("")
        self.setAccessibleName("显示平滑")
        self.setFixedSize(28, 26)
        self.setIconSize(QSize(16, 16))
        self.setCursor(Qt.PointingHandCursor)
        self.setFocusPolicy(Qt.StrongFocus)
        self.clicked.connect(self._on_clicked)
        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        self.sync_from_service()

    def smoothing_mode(self) -> str:
        return self._mode

    def apply_theme(self) -> None:
        self._apply_visual_state()

    def _apply_visual_state(self) -> None:
        from bandscope.ui.vector_icons import vector_icon

        mode = self._mode
        dark = theme.current_theme() == "dark"
        if mode == "soft":
            if dark:
                bg, border, fg = "#666C77", "#7A818D", "#F2F4F7"
                hover_bg, hover_border = "#747B87", "#8B929E"
            else:
                bg, border, fg = "#AEB3BC", "#8E95A0", "#1E2228"
                hover_bg, hover_border = "#9DA3AE", "#767E8A"
        elif mode == "smooth":
            bg = theme.ACCENT
            border = theme.ACCENT
            fg = theme.ACCENT_ON
            hover_bg = theme.ACCENT_HOVER
            hover_border = theme.ACCENT_HOVER
        else:
            if dark:
                bg, border, fg = "transparent", "transparent", theme.TEXT_2
                hover_bg, hover_border = theme.BG_4, theme.BORDER_HEX
            else:
                bg, border, fg = "#FFFFFF", theme.BORDER_HEX, theme.TEXT_2
                hover_bg, hover_border = "#F0F2F5", theme.TEXT_3
        self.setProperty("smoothingState", mode)
        self.setToolTip(self._TOOLTIPS.get(mode, self._TOOLTIPS["off"]))
        self.setAccessibleName(f"显示平滑：{ {'off': '关闭', 'soft': '柔和', 'smooth': '平滑'}.get(mode, '关闭') }")
        disabled_bg = theme.BG_3
        disabled_fg = theme.TEXT_3
        disabled_border = theme.BORDER
        style = (
            "QPushButton {"
            f" background-color: {bg}; color: {fg}; border: 1px solid {border};"
            f" border-radius: {theme.R_S}px; padding: 0; min-height: 24px; min-width: 26px;"
            " }"
            "QPushButton:hover {"
            f" background-color: {hover_bg}; border-color: {hover_border};"
            " }"
            "QPushButton:focus {"
            f" border: 1px solid {theme.TEXT_2};"
            " }"
            "QPushButton:disabled {"
            f" background-color: {disabled_bg}; color: {disabled_fg};"
            f" border: 1px solid {disabled_border};"
            " }"
        )
        theme.set_stylesheet_if_changed(self, style)
        icon_color = disabled_fg if not self.isEnabled() else fg
        self.setIcon(vector_icon("display_smoothing", color=icon_color))
        self.setIconSize(QSize(16, 16))
        self.update()

    def setEnabled(self, enabled: bool) -> None:  # noqa: N802 - Qt override
        super().setEnabled(enabled)
        self._apply_visual_state()

    def sync_from_service(self) -> None:
        from bandscope.core.display_style import normalize_display_smoothing

        mode = "off"
        if self._service is not None:
            view_id = _active_view_id(self._ctx, self._service)
            try:
                getter = getattr(self._service, "display_smoothing", None)
                if callable(getter):
                    mode = normalize_display_smoothing(getter(view_id=view_id or None))
            except Exception:
                mode = "off"
        self._mode = mode
        self._apply_visual_state()

    def _on_clicked(self, *_args: Any) -> None:
        if self._service is None:
            return
        view_id = _active_view_id(self._ctx, self._service)
        try:
            cycler = getattr(self._service, "cycle_display_smoothing", None)
            if callable(cycler):
                self._mode = str(cycler(view_id=view_id or None) or "off")
                self._apply_visual_state()
        except Exception:
            pass

    def _on_state(self, event: str, payload: Mapping[str, Any]) -> None:
        if event in ("active_changed", "display_smoothing_changed"):
            self.sync_from_service()


class ToolbarFocusButton(ActionButton):
    """``anchor:tool.focus``：「专注画布」，仅多视图显示并切换工作区放大态。"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        ctx: Any = None,
        service: Optional[Any] = None,
    ) -> None:
        super().__init__(parent)
        self.setObjectName("display_tool_focus")
        self._ctx = ctx
        self._service = service
        self._syncing = False
        self.setCheckable(True)
        _configure_toolbar_button(self, "专注画布", "ic_fluent_full_screen_maximize_regular")
        self.setProperty("workspaceChecked", True)
        self.clicked.connect(self._on_clicked)
        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        subscribe = getattr(ctx, "subscribe", None)
        if callable(subscribe):
            subscription = subscribe("workspace.view_zoom_changed", lambda *_: self.sync_from_workspace())
            if hasattr(subscription, "dispose"):
                self.destroyed.connect(lambda *_: subscription.dispose())
        self.sync_from_workspace()

    def _workspace(self) -> Any:
        return _resolve_ctx_service(self._ctx, CORE_WORKSPACE)

    @staticmethod
    def _is_zoomed(workspace) -> bool:
        # 放大属于整个网格。切换时焦点和放大目标可能分两次更新。
        if workspace is None:
            return False
        views = getattr(workspace, "list_views", None)
        records = views() if callable(views) else (workspace.active_view(),)
        return any(getattr(view, "is_zoomed", False) for view in records)

    def sync_from_workspace(self) -> None:
        self._present(self._is_zoomed(self._workspace()))

    def _present(self, zoomed: bool) -> None:
        if getattr(self, "_presented_zoom", None) == zoomed and self.isChecked() == zoomed:
            return
        self._presented_zoom = zoomed
        self._syncing = True
        try:
            blocker = QSignalBlocker(self)
            self.setChecked(bool(zoomed))
            del blocker
            if zoomed:
                theme.set_button_icon(
                    self, "ic_fluent_full_screen_minimize_regular", 16
                )
                self.setToolTip("恢复多视图")
            else:
                theme.set_button_icon(
                    self, "ic_fluent_full_screen_maximize_regular", 16
                )
                self.setToolTip("专注画布：放大当前视图为唯一视图")
            self.setIconSize(QSize(16, 16))
        finally:
            self._syncing = False

    def _on_clicked(self, *_args: Any) -> None:
        workspace = self._workspace()
        if workspace is None:
            self.sync_from_workspace()
            return
        try:
            view = workspace.active_view()
        except Exception:
            view = None
        if view is None:
            self.sync_from_workspace()
            return
        view_id = str(getattr(view, "view_id", "") or "")
        if not view_id:
            self.sync_from_workspace()
            return
        target = not self._is_zoomed(workspace)
        try:
            workspace.set_view_zoomed(view_id, target)
        except Exception:
            pass
        self.sync_from_workspace()

    def _on_state(self, event: str, payload: Mapping[str, Any]) -> None:
        if event == "active_changed":
            self.sync_from_workspace()


__all__ = [
    "CameraCard",
    "ToolbarFlipButton",
    "ToolbarFocusButton",
    "ToolbarResetButton",
    "ToolbarSmoothingButton",
    "ROTATION_DISABLED_REASON",
    "rotation_tooltip",

    "LevelsCard",
    "OpacityCard",
    "AxisIntervalBarWidget",
    "TimelineBarWidget",
    "RotationToolWidget",
]
