# -*- coding: utf-8 -*-
"""``builtin.display_controls`` 的槽位控件：拆分为相机/色阶/不透明度卡片、底栏区间条与时间轴、旋转工具。"""
from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional

from PyQt5.QtCore import QSignalBlocker, Qt, pyqtSignal
from PyQt5.QtWidgets import QFrame, QLabel, QToolButton, QVBoxLayout, QWidget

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
from bandscope.builtin.display_controls.rotation_dial import RotationDial
from bandscope.builtin.display_controls.timeline_bar import TimelineBar
from bandscope.core.camera_pose import CameraPose
from bandscope.rendering.color_mapping import DEFAULT_COLORMAP
from bandscope.ui.opacity_curve_editor import OpacityCurveEditor
from bandscope.ui.ui_controls import ActionButton, RotationSpinBox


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
        layout.setSpacing(6)
        title = QLabel("视角", self)
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        self.panel = CameraViewPanel(self)
        layout.addWidget(self.panel)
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
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        title = QLabel("色阶", self)
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        input_label = QLabel("输入色阶 · 累计直方图", self)
        input_label.setObjectName("display_levels_histogram_label")
        input_label.setStyleSheet(theme.field_label_qss())
        layout.addWidget(input_label)
        self.levels_editor = LevelsEditor(self)
        layout.addWidget(self.levels_editor)
        self.colormap_selector = OutputColormapSelector(self)
        layout.addWidget(self.colormap_selector)
        self.colormap_range_editor = ColormapRangeEditor(self.get_selected_cmap(), self)
        layout.addWidget(self.colormap_range_editor)
        self._levels_tooltip = self.levels_editor.toolTip()
        self._range_tooltip = self.colormap_range_editor.toolTip()
        for slider in (
            self.levels_editor.black,
            self.levels_editor.gray,
            self.levels_editor.white,
        ):
            slider.valueChanged.connect(self._on_levels_changed)
        self.colormap_selector.colormap_changed.connect(self._on_colormap_selected)
        for slider in (self.colormap_range_editor.cmap_low, self.colormap_range_editor.cmap_high):
            slider.valueChanged.connect(self._on_range_changed)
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

    def _on_levels_changed(self, *_args: Any) -> None:
        if self._syncing or self._service is None:
            return
        try:
            self._service.set_levels(
                self._page_id,
                self.levels_editor.black.value(),
                self.levels_editor.gray.value(),
                self.levels_editor.white.value(),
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
                self._service.set_colormap(self._page_id, name)
            except Exception:
                return
        self.style_changed.emit()

    def _on_range_changed(self, *_args: Any) -> None:
        if self._syncing or self._service is None:
            return
        low, high = self.colormap_range_editor.get_range()
        try:
            self._service.set_colormap_range(self._page_id, low, high)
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
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        title = QLabel("不透明度", self)
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        self.opacity_editor = OpacityCurveEditor(self)
        layout.addWidget(self.opacity_editor)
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

    def _on_value_changed(self) -> None:
        if self._syncing or self._service is None:
            return
        try:
            previous = self._service.display_style(self._page_id)["opacity"]
        except Exception:
            return
        interpolation = self.opacity_editor.interpolation()
        segments = None
        if str(interpolation) == str(previous.get("interpolation", "linear")):
            segments = self.opacity_editor.segments()
        try:
            self._service.set_opacity_points(
                self._page_id,
                self.opacity_editor.points(),
                interpolation=interpolation,
                segments=segments,
            )
        except Exception:
            return
        self.value_changed.emit()

    def _on_value_committed(self) -> None:
        if self._syncing:
            return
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
        if self._service is None:
            return
        space = self.controller.space
        interval = self.controller.interval
        if space is None or interval is None:
            return
        try:
            self._service.remember_interval(self._page_id, "axis", space, interval)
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
        if self._service is None or self._space is None or self._interval is None:
            return
        try:
            self._service.remember_interval(self._page_id, "time", self._space, self._interval)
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

    def _dispose_popups(self) -> None:
        try:
            control = self.bar.time_interval_control
            control.range_slider.coordinate_popup.close()
            control.range_slider.lock_badge.hide()
        except Exception:
            pass


class RotationToolWidget(QFrame):
    """``anchor:tool.rotation``：Kx-Ky 平面旋转旋钮、数值输入与归零。"""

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
        self._editor_dirty = False
        self._suppress_commit = False
        self._last_request = None
        self._fallback_controller = RotationController(str(view_id or ""))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)
        title = QLabel("平面旋转 / °", self)
        title.setObjectName("display_rotation_title")
        title.setAlignment(Qt.AlignCenter)
        title.setStyleSheet(theme.field_label_qss())
        layout.addWidget(title)
        self.dial = RotationDial(self)
        self.dial.setFixedSize(120, 120)
        self.edit_rotation = RotationSpinBox(self.dial)
        self.edit_rotation.setAccessibleName("Z 轴旋转角度")
        self.edit_rotation.setRange(-360.0, 360.0)
        self.edit_rotation.setDecimals(2)
        self.edit_rotation.setSingleStep(1.0)
        self.edit_rotation.setButtonSymbols(RotationSpinBox.NoButtons)
        self.edit_rotation.setAlignment(Qt.AlignCenter)
        self.edit_rotation.setFixedSize(78, 26)
        self.edit_rotation.setToolTip("输入 -360° 到 +360°；上下键每次调整 1°；回车提交")
        self.edit_rotation.setValue(0.0)
        self.dial.set_value_editor(self.edit_rotation)
        layout.addWidget(self.dial, 0, Qt.AlignCenter)
        self.zero_button = ActionButton(self)
        self.zero_button.setObjectName("display_rotation_zero")
        self.zero_button.setText("归零")
        self.zero_button.setAccessibleName("旋转角度归零")
        self.zero_button.setFixedHeight(26)
        self.zero_button.setToolTip("立即恢复 0°，保持相机位置和朝向")
        theme.style_push_button(self.zero_button, "quiet")
        layout.addWidget(self.zero_button)
        self.dial.angle_changed.connect(self._on_dial_angle)
        self.dial.drag_finished.connect(self._on_drag_finished)
        self.edit_rotation.textChanged.connect(self._on_editor_text_changed)
        self.edit_rotation.editingFinished.connect(self._on_editing_finished)
        self.zero_button.clicked.connect(self.zero_angle)
        self._cleanup = _bind_listener(service, self._on_state)
        self.destroyed.connect(lambda *_args: self._cleanup())
        initial_view = str(view_id or "")
        if not initial_view and service is not None:
            try:
                initial_view = service.active_view_id or ""
            except Exception:
                initial_view = ""
        self.bind_view(initial_view)
        self.adjustSize()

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

    def bind_view(self, view_id: str) -> None:
        self._view_id = str(view_id or "")
        controller = self.controller
        self._present_angle(controller.angle)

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
            self.bind_view(str(payload.get("view_id") or ""))
        elif event == "rotation_changed" and str(payload.get("view_id") or "") == self._view_id:
            # 数值框正在键入时不得用自身预览事件回写格式，避免吞掉小数点/负号输入。
            if self._editor_dirty:
                return
            angle = payload.get("angle")
            if isinstance(angle, (int, float)):
                self._present_angle(float(angle))

    def dispose(self) -> None:
        self._suppress_commit = True
        try:
            self.dial.cancel_drag()
        except Exception:
            pass
        self._cleanup()


__all__ = [
    "CameraCard",
    "LevelsCard",
    "OpacityCard",
    "AxisIntervalBarWidget",
    "TimelineBarWidget",
    "RotationToolWidget",
]
