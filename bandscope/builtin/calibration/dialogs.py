# -*- coding: utf-8 -*-
"""builtin.calibration 两点定标对话框（动量 Kx/Ky + K0 与能量 E1/E2 + E0）。

迁入自 legacy ui 对话框，改为吃契约 DataSnapshot（array + axes），完整保留既有切片滑条、
选点/参考线手柄、目标间距/单位与「仅应用零点」交互及全部数值口径。
"""
from __future__ import annotations

import numpy as np
import matplotlib.patheffects as path_effects
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas as FigureCanvas
from matplotlib.figure import Figure
from matplotlib.transforms import blended_transform_factory
from PyQt5 import sip
from PyQt5.QtCore import Qt, pyqtSignal
from PyQt5.QtGui import QCursor, QKeySequence
from PyQt5.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QScrollArea,
    QShortcut,
    QSizePolicy,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from bandscope.core.axis_interval import AxisSpace, nearest_index
from bandscope.rendering.path_slice import axis_edges
from bandscope.ui import theme
from bandscope.ui.dual_range_slider import DualRangeSlider

from .snapshot import SnapshotCalibrationData


class CalibrationSliceSlider(DualRangeSlider):
    valueChanged = pyqtSignal(int)
    intervalChanged = pyqtSignal()

    def __init__(
        self,
        axis_key,
        coordinates,
        *,
        label=None,
        unit="",
        source="file",
        index=0,
        parent=None,
    ):
        super().__init__(parent)
        self.rebind(
            axis_key,
            coordinates,
            label=label,
            unit=unit,
            source=source,
            index=index,
        )
        self.endpointPreview.connect(self._change_endpoint)
        self.endpointCommitted.connect(self._change_endpoint)
        self.centerPreview.connect(self._change_center)
        self.centerCommitted.connect(self._change_center)
        self.lockRequested.connect(self._change_lock)

    def rebind(
        self,
        axis_key,
        coordinates,
        *,
        label=None,
        unit="",
        source="file",
        index=0,
    ):
        self.coordinate_popup.hide()
        self.space = AxisSpace(
            axis_key,
            coordinates,
            label=label,
            unit=unit,
            source=source,
        )
        initial = self.space.coords[self._bounded_value(index)]
        self.interval = self.space.as_interval(low=initial, up=initial, locked=True)
        self.sync(self.space, self.interval)

    def _bounded_value(self, value):
        return max(0, min(int(value), self.space.sample_count - 1))

    def minimum(self):
        return 0

    def maximum(self):
        return self.space.sample_count - 1

    def value(self):
        return nearest_index(self.space.coords, self.interval.center)

    def selected_indices(self):
        return self.interval.to_indices(self.space.coords)

    def setValue(self, value):
        index = self._bounded_value(value)
        previous = self._state()
        previous_value = self.value()
        self.interval.set_length(0.0)
        self.interval.set_center(float(self.space.coords[index]))
        self.interval.set_locked(True)
        self._sync_after_change(previous, previous_value)

    def _state(self):
        return self.interval.low, self.interval.up, self.interval.locked

    def _sync_after_change(self, previous, previous_value):
        self.sync(self.space, self.interval)
        if self._state() != previous:
            self.intervalChanged.emit()
        value = self.value()
        if value != previous_value:
            self.valueChanged.emit(value)

    def _change_endpoint(self, endpoint, value):
        previous = self._state()
        previous_value = self.value()
        if endpoint == "low":
            self.interval.set_low(value)
        else:
            self.interval.set_up(value)
        self._sync_after_change(previous, previous_value)

    def _change_center(self, value):
        previous = self._state()
        previous_value = self.value()
        self.interval.set_center(value)
        self._sync_after_change(previous, previous_value)

    def _change_lock(self, locked):
        previous = self._state()
        previous_value = self.value()
        self.interval.set_locked(locked)
        self._sync_after_change(previous, previous_value)


class MomentumCalibrationDialog(QDialog):
    apply_requested = pyqtSignal(tuple, tuple, float, str)
    zero_apply_requested = pyqtSignal(tuple)
    save_requested = pyqtSignal()

    def __init__(self, snapshot, *, energy_index=0, scan_index=0, parent=None):
        super().__init__(parent)
        self.snapshot = snapshot
        self.core = (
            snapshot if isinstance(snapshot, SnapshotCalibrationData) else SnapshotCalibrationData(snapshot)
        )
        core = self.core
        self.raw_data = np.asarray(core.raw_data)
        if self.raw_data.ndim != 4 or any(length < 1 for length in self.raw_data.shape):
            raise ValueError("两点定标需要非空的 canonical [X, Y, E, T] 数据体。")
        self.x = self._coordinates("X", self.raw_data.shape[0])
        self.y = self._coordinates("Y", self.raw_data.shape[1])
        self.energy = self._coordinates("E", self.raw_data.shape[2])
        self.scan = self._coordinates("delay", self.raw_data.shape[3])
        self._points = []
        self._zero_point = None
        self._applied = False
        self._saved = False
        self._distance_touched = False
        self._status_error = False

        self.setWindowTitle("Kx / Ky 两点距离定标")
        self.setModal(False)
        self.resize(920, 720)
        self.setMinimumSize(640, 600)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        title = QLabel("Kx / Ky 两点距离定标", self)
        self.title_label = title
        title.setStyleSheet(theme.card_title_qss())
        root.addWidget(title)
        subtitle = QLabel(
            "在同一 XY 切片上选取两点确定间距，可选 K0 作为独立零点；切片取区间中心最近采样（不积分），仅统一缩放并按 K0 平移 Kx、Ky，保留方向、采样比例与强度数据。",
            self,
        )
        self.subtitle_label = subtitle
        subtitle.setWordWrap(True)
        subtitle.setStyleSheet(theme.field_label_qss())
        root.addWidget(subtitle)

        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_plot())
        self.side_panel = QWidget(self.splitter)
        side_layout = QVBoxLayout(self.side_panel)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(8)
        self.controls = self._build_controls()
        self.scroll_area = QScrollArea(self.side_panel)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setWidget(self.controls)
        side_layout.addWidget(self.scroll_area, 1)
        self.action_area = self._build_action_area(self.side_panel)
        side_layout.addWidget(self.action_area)
        self.side_panel.setMinimumWidth(276)
        self.side_panel.setMaximumWidth(340)
        self.splitter.addWidget(self.side_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([580, 300])
        root.addWidget(self.splitter, 1)

        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumHeight(20)
        root.addWidget(self.status_label)
        action_row = QHBoxLayout()
        action_row.setSpacing(8)
        action_row.addStretch(1)
        self.close_button = QPushButton("关闭", self)
        self.close_button.setAccessibleName("关闭两点定标")
        self.close_button.clicked.connect(self.reject)
        action_row.addWidget(self.close_button)
        root.addLayout(action_row)

        self._undo_shortcut = QShortcut(QKeySequence.Undo, self)
        self._undo_shortcut.activated.connect(self.undo_point)
        self._delete_shortcut = QShortcut(QKeySequence.Delete, self)
        self._delete_shortcut.activated.connect(self.clear_points)

        self.energy_slider.setValue(self._bounded_index(energy_index, self.raw_data.shape[2]))
        self.scan_slider.setValue(self._bounded_index(scan_index, self.raw_data.shape[3]))
        self._connect_changes()
        self._apply_theme()
        self._refresh_slice()
        self._refresh_points()
        self._refresh_zero()
        theme.changed.connect(self._on_theme_changed)
        self.destroyed.connect(self._disconnect_theme)

    def _coordinates(self, role, length, core=None):
        source = self.core if core is None else core
        values = source.coords.get(role)
        if values is None:
            values = np.arange(length, dtype=np.float64)
        values = np.asarray(values, dtype=np.float64).reshape(-1)
        if values.size != length or not np.isfinite(values).all():
            raise ValueError(f"{role} 坐标与数据维度不匹配或包含非有限值。")
        return values

    @staticmethod
    def _bounded_index(value, length):
        return max(0, min(int(value), int(length) - 1))

    def _build_plot(self):
        card = QFrame(self)
        card.setObjectName("calibrationPlotCard")
        self.plot_card = card
        layout = QVBoxLayout(card)
        layout.setContentsMargins(8, 8, 8, 8)
        self.figure = Figure(figsize=(5.6, 4.8), dpi=100, constrained_layout=True)
        self.canvas = FigureCanvas(self.figure)
        self.canvas.setMinimumSize(320, 300)
        self.canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.canvas.setFocusPolicy(Qt.ClickFocus)
        self.canvas.setAccessibleName("XY 动量切片选点画布")
        self.axes = self.figure.add_subplot(111)
        self.image = self.axes.pcolormesh(
            axis_edges(self.x),
            axis_edges(self.y),
            np.ma.masked_invalid(self.raw_data[:, :, 0, 0].T),
            cmap="magma",
            shading="auto",
            rasterized=True,
        )
        self.axes.set_aspect("equal", adjustable="box")
        self._selection_line, = self.axes.plot(
            [], [], color="#FFFFFF", linewidth=1.6, zorder=20
        )
        self._markers = self.axes.scatter(
            [], [], s=58, facecolors="#FFFFFF", edgecolors="#17191C", linewidths=1.2, zorder=21
        )
        self._point_annotations = [
            self.axes.text(0, 0, name, color="#FFFFFF", fontsize=10, fontweight="bold", zorder=22)
            for name in ("P1", "P2")
        ]
        for annotation in self._point_annotations:
            annotation.set_visible(False)
        self._zero_marker = self.axes.scatter(
            [], [], s=120, marker="*", facecolors="#54D6FF",
            edgecolors="#17191C", linewidths=1.0, zorder=23,
        )
        self._zero_annotation = self.axes.text(
            0, 0, "K0", color="#54D6FF", fontsize=10, fontweight="bold", zorder=24
        )
        self._zero_marker.set_visible(False)
        self._zero_annotation.set_visible(False)
        self.canvas.mpl_connect("button_press_event", self._on_canvas_press)
        layout.addWidget(self.canvas)
        return card

    def _build_controls(self):
        panel = QWidget(self.splitter)
        panel.setMinimumWidth(270)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 4, 4, 4)
        layout.setSpacing(9)

        slice_title = QLabel("切片", panel)
        self.slice_title_label = slice_title
        slice_title.setStyleSheet(theme.section_label_qss())
        layout.addWidget(slice_title)
        energy_header = QHBoxLayout()
        energy_header.addWidget(QLabel("能量切片", panel))
        energy_header.addStretch(1)
        self.energy_value_label = QLabel(panel)
        self.energy_value_label.setStyleSheet(theme.slider_value_qss())
        energy_header.addWidget(self.energy_value_label)
        layout.addLayout(energy_header)
        self.energy_slider = CalibrationSliceSlider(
            "E",
            self.energy,
            label="能量",
            unit=str(self.core.coord_units.get("E") or ""),
            source=(getattr(self.core, "coord_sources", None) or {}).get("E", "index"),
            parent=panel,
        )
        self.energy_slider.setAccessibleName("定标能量切片区间")
        layout.addWidget(self.energy_slider)

        self.scan_widgets = [QLabel(getattr(self.core, "scan_name", "扫描帧"), panel)]
        scan_header = QHBoxLayout()
        scan_header.addWidget(self.scan_widgets[0])
        scan_header.addStretch(1)
        self.scan_value_label = QLabel(panel)
        self.scan_value_label.setStyleSheet(theme.slider_value_qss())
        self.scan_widgets.append(self.scan_value_label)
        scan_header.addWidget(self.scan_value_label)
        self.scan_header_layout = scan_header
        layout.addLayout(scan_header)
        self.scan_slider = CalibrationSliceSlider(
            "delay",
            self.scan,
            label=getattr(self.core, "scan_name", "扫描帧"),
            unit=str(getattr(self.core, "scan_unit", None) or self.core.coord_units.get("delay") or ""),
            source=(getattr(self.core, "coord_sources", None) or {}).get("delay", "index"),
            parent=panel,
        )
        self.scan_slider.setAccessibleName("定标扫描帧区间")
        layout.addWidget(self.scan_slider)
        self.scan_widgets.append(self.scan_slider)

        separator = QFrame(panel)
        self.separator = separator
        separator.setFrameShape(QFrame.HLine)
        separator.setStyleSheet(f"color: {theme.BORDER_HEX};")
        layout.addWidget(separator)

        points_header = QHBoxLayout()
        points_title = QLabel("两点", panel)
        self.points_title_label = points_title
        points_title.setStyleSheet(theme.section_label_qss())
        points_header.addWidget(points_title)
        points_header.addStretch(1)
        self.undo_button = QPushButton("撤销", panel)
        self.undo_button.setAccessibleName("撤销定标点")
        self.clear_button = QPushButton("清除", panel)
        self.clear_button.setAccessibleName("清除定标点")
        points_header.addWidget(self.undo_button)
        points_header.addWidget(self.clear_button)
        layout.addLayout(points_header)
        self.point_hint_label = QLabel(panel)
        self.point_hint_label.setWordWrap(True)
        self.point_hint_label.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.point_hint_label)
        self.point_a_label = QLabel("P1  尚未选择", panel)
        self.point_b_label = QLabel("P2  尚未选择", panel)
        for label in (self.point_a_label, self.point_b_label):
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            label.setWordWrap(True)
            label.setStyleSheet(theme.slider_value_qss())
            layout.addWidget(label)

        zero_header = QHBoxLayout()
        self.zero_title_label = QLabel("零点（可选）", panel)
        self.zero_title_label.setStyleSheet(theme.section_label_qss())
        zero_header.addWidget(self.zero_title_label)
        zero_header.addStretch(1)
        self.zero_button = QPushButton("图上选点", panel)
        self.zero_button.setAccessibleName("选择动量零点")
        self.zero_button.setCheckable(True)
        self.clear_zero_button = QPushButton("清除", panel)
        self.clear_zero_button.setAccessibleName("清除动量零点")
        self.clear_zero_button.setEnabled(False)
        zero_header.addWidget(self.zero_button)
        zero_header.addWidget(self.clear_zero_button)
        layout.addLayout(zero_header)
        self.zero_hint_label = QLabel(
            "点击“图上选点”后在切片中单击 K0；「仅应用零点」只平移坐标，不改变当前定标比例。", panel
        )
        self.zero_hint_label.setWordWrap(True)
        self.zero_hint_label.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.zero_hint_label)
        self.zero_value_label = QLabel(panel)
        self.zero_value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.zero_value_label.setWordWrap(True)
        self.zero_value_label.setStyleSheet(theme.slider_value_qss())
        layout.addWidget(self.zero_value_label)

        measurement_form = QFormLayout()
        measurement_form.setHorizontalSpacing(10)
        measurement_form.setVerticalSpacing(7)
        self.source_distance_label = QLabel("–", panel)
        self.scale_label = QLabel("–", panel)
        for label in (self.source_distance_label, self.scale_label):
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            label.setStyleSheet(theme.slider_value_qss())
        measurement_form.addRow("当前间距", self.source_distance_label)
        measurement_form.addRow("统一比例", self.scale_label)
        layout.addLayout(measurement_form)

        self.distance_input = QDoubleSpinBox(panel)
        self.distance_input.setAccessibleName("两点实际间距")
        self.distance_input.setRange(1e-12, 1e12)
        self.distance_input.setDecimals(9)
        self.distance_input.setSingleStep(0.1)
        self.distance_input.setValue(1.0)
        self.distance_input.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.distance_input.setKeyboardTracking(False)
        self.distance_input.setStyleSheet(theme.value_input_qss())
        self.distance_input.setFixedHeight(31)
        measurement_form.addRow("实际间距", self.distance_input)

        x_unit = str(self.core.coord_units.get("X") or "")
        y_unit = str(self.core.coord_units.get("Y") or "")
        common_unit = x_unit if x_unit == y_unit else ""
        self.unit_edit = QLineEdit(common_unit or "Å⁻¹", panel)
        self.unit_edit.setAccessibleName("定标距离单位")
        self.unit_edit.setPlaceholderText("例如 Å⁻¹")
        self.unit_edit.setStyleSheet(theme.value_input_qss())
        self.unit_edit.setFixedHeight(31)
        measurement_form.addRow("单位", self.unit_edit)
        layout.addSpacing(4)

        layout.addStretch(1)
        return panel

    def _build_action_area(self, parent):
        area = QFrame(parent)
        area.setObjectName("calibrationActionArea")
        layout = QVBoxLayout(area)
        layout.setContentsMargins(12, 8, 4, 4)
        layout.setSpacing(8)
        self.apply_button = QPushButton("应用定标", area)
        self.apply_button.setAccessibleName("应用两点动量定标")
        self.apply_button.setToolTip("将两点间距设为实际值，统一缩放 Kx 与 Ky，并以可选 K0 为零点")
        self.apply_zero_button = QPushButton("仅应用零点", area)
        self.apply_zero_button.setAccessibleName("仅应用动量零点")
        self.apply_zero_button.setToolTip("只平移 Kx、Ky 使 K0 为零，保留当前比例、采样间距与单位")
        self.apply_zero_button.setEnabled(False)
        self.save_button = QPushButton("保存数据体…", area)
        self.save_button.setAccessibleName("保存定标数据体")
        self.save_button.setToolTip("应用成功后，导出包含完整强度与坐标元数据的 .mat 或 .npz")
        self.save_button.setEnabled(False)
        layout.addWidget(self.apply_button)
        layout.addWidget(self.apply_zero_button)
        layout.addWidget(self.save_button)
        return area

    def _connect_changes(self):
        self.energy_slider.intervalChanged.connect(self._on_slice_changed)
        self.scan_slider.intervalChanged.connect(self._on_slice_changed)
        self.distance_input.valueChanged.connect(self._on_distance_changed)
        self.unit_edit.textChanged.connect(self._on_settings_changed)
        self.undo_button.clicked.connect(self.undo_point)
        self.clear_button.clicked.connect(self.clear_points)
        self.zero_button.toggled.connect(self._on_zero_mode_toggled)
        self.clear_zero_button.clicked.connect(self.clear_zero)
        self.apply_button.clicked.connect(self._request_apply)
        self.apply_zero_button.clicked.connect(self._request_zero_apply)
        self.save_button.clicked.connect(self._request_save)

    def _apply_theme(self):
        self.setStyleSheet(
            f"QDialog {{ background: {theme.BG_2}; color: {theme.TEXT_1}; }}"
            f"QLabel {{ color: {theme.TEXT_1}; }}"
        )
        self.title_label.setStyleSheet(theme.card_title_qss())
        for label in (self.subtitle_label, self.point_hint_label, self.zero_hint_label):
            label.setStyleSheet(theme.field_label_qss())
        for label in (self.slice_title_label, self.points_title_label, self.zero_title_label):
            label.setStyleSheet(theme.section_label_qss())
        for label in (
            self.energy_value_label,
            self.scan_value_label,
            self.point_a_label,
            self.point_b_label,
            self.zero_value_label,
            self.source_distance_label,
            self.scale_label,
        ):
            label.setStyleSheet(theme.slider_value_qss())
        self.separator.setStyleSheet(f"color: {theme.BORDER_HEX};")
        self.plot_card.setStyleSheet(
            f"QFrame#calibrationPlotCard {{ background: {theme.BG_1};"
            f"border: 1px solid {theme.BORDER_HEX}; border-radius: 8px; }}"
        )
        self.action_area.setStyleSheet(
            f"QFrame#calibrationActionArea {{ background: {theme.BG_2};"
            f"border-top: 1px solid {theme.BORDER_HEX}; }}"
        )
        for button in (
            self.undo_button, self.clear_button, self.zero_button,
            self.clear_zero_button, self.apply_zero_button, self.close_button, self.save_button,
        ):
            theme.style_push_button(button, "secondary")
        self.zero_button.setStyleSheet(
            self.zero_button.styleSheet()
            + f"QPushButton:checked {{ background: {theme.ACCENT_SOFT}; color: {theme.ACCENT};"
            f"border: 1px solid {theme.ACCENT}; }}"
        )
        theme.style_push_button(self.apply_button, "primary")
        self.distance_input.setStyleSheet(theme.value_input_qss())
        self.unit_edit.setStyleSheet(theme.value_input_qss())
        self.figure.set_facecolor(theme.BG_1)
        self.axes.set_facecolor(theme.CANVAS_BG)
        self.axes.tick_params(colors=theme.TEXT_2, labelsize=9)
        self.axes.xaxis.label.set_color(theme.TEXT_2)
        self.axes.yaxis.label.set_color(theme.TEXT_2)
        for spine in self.axes.spines.values():
            spine.set_color(theme.BORDER_HEX)
        self._set_status(self.status_label.text(), error=self._status_error)
        self.canvas.draw_idle()

    def _on_theme_changed(self, _name):
        if not sip.isdeleted(self):
            self._apply_theme()

    def _disconnect_theme(self, *_args):
        theme.changed.disconnect(self._on_theme_changed)

    @property
    def energy_index(self):
        return int(self.energy_slider.value())

    @property
    def scan_index(self):
        return int(self.scan_slider.value())

    @property
    def point_a(self):
        return tuple(self._points[0]) if self._points else None

    @property
    def point_b(self):
        return tuple(self._points[1]) if len(self._points) > 1 else None

    @property
    def zero_point(self):
        return tuple(self._zero_point) if self._zero_point is not None else None

    def _on_canvas_press(self, event):
        if event.button != 1 or event.inaxes is not self.axes:
            return
        if event.xdata is None or event.ydata is None:
            return
        point = (
            float(self.core.physical_to_logical("X", event.xdata, clamp=True)),
            float(self.core.physical_to_logical("Y", event.ydata, clamp=True)),
        )
        if not self._point_in_bounds(point):
            self._set_status("选点超出数据范围，请在有效 Kx / Ky 坐标内点击。", error=True)
            return
        if self.zero_button.isChecked():
            self._zero_point = point
            self.zero_button.setChecked(False)
            self._refresh_zero()
            return
        if len(self._points) < 2:
            self._points.append(point)
        else:
            self._points[1] = point
        self._refresh_points()

    def _point_in_bounds(self, point):
        return bool(
            np.isfinite(point).all()
            and 0.0 <= point[0] <= self.raw_data.shape[0] - 1
            and 0.0 <= point[1] <= self.raw_data.shape[1] - 1
        )

    def undo_point(self):
        if not self._points:
            return
        self._points.pop()
        self._refresh_points()

    def clear_points(self):
        self._points.clear()
        self._refresh_points()

    def clear_zero(self):
        if self._zero_point is None:
            return
        self._zero_point = None
        self._refresh_zero()

    def _on_zero_mode_toggled(self, checked):
        self.canvas.setCursor(QCursor(Qt.CrossCursor if checked else Qt.ArrowCursor))
        self._refresh_interaction_hint()

    def _refresh_interaction_hint(self):
        if self.zero_button.isChecked():
            hint = "正在选择 K0：在 XY 切片上左键单击零点，再次点击按钮可取消。"
        elif not self._points:
            hint = "左键选择 P1。"
        elif len(self._points) == 1:
            hint = "左键选择 P2；Ctrl+Z 可撤销。"
        else:
            hint = "再次左键点击可替换 P2；Ctrl+Z 撤销，Delete 清除。"
        self.point_hint_label.setText(hint)

    def _refresh_zero(self):
        self._invalidate_application()
        self.clear_zero_button.setEnabled(self._zero_point is not None)
        self.apply_zero_button.setEnabled(self._zero_point is not None)
        if self._zero_point is None:
            self.zero_value_label.setText("K0  尚未选择（保留当前零点）")
        else:
            physical = self._physical_point(self._zero_point)
            self.zero_value_label.setText(
                f"K0  逻辑 ({self._zero_point[0]:.3f}, {self._zero_point[1]:.3f})\n"
                f"     Kx {physical[0]:.5g} · Ky {physical[1]:.5g}"
            )
        self._refresh_interaction_hint()
        self._refresh_overlay()

    def _refresh_points(self):
        self._invalidate_application()
        self.undo_button.setEnabled(bool(self._points))
        self.clear_button.setEnabled(bool(self._points))
        self._refresh_point_labels()
        self._refresh_interaction_hint()
        self._refresh_measurement(reset_target=len(self._points) == 2)
        self._refresh_overlay()

    def _refresh_point_labels(self):
        for label, point, name in (
            (self.point_a_label, self.point_a, "P1"),
            (self.point_b_label, self.point_b, "P2"),
        ):
            if point is None:
                label.setText(f"{name}  尚未选择")
                continue
            physical = self._physical_point(point)
            label.setText(
                f"{name}  逻辑 ({point[0]:.3f}, {point[1]:.3f})\n"
                f"     Kx {physical[0]:.5g} · Ky {physical[1]:.5g}"
            )

    def _physical_point(self, point):
        return (
            float(self.core.logical_to_physical("X", point[0], clamp=False)),
            float(self.core.logical_to_physical("Y", point[1], clamp=False)),
        )

    def _refresh_overlay(self):
        physical = [self._physical_point(point) for point in self._points]
        if physical:
            points = np.asarray(physical, dtype=np.float64)
            self._markers.set_offsets(points)
            self._markers.set_visible(True)
        else:
            self._markers.set_offsets(np.empty((0, 2)))
            self._markers.set_visible(False)
        if len(physical) == 2:
            self._selection_line.set_data(points[:, 0], points[:, 1])
        else:
            self._selection_line.set_data([], [])
        for index, annotation in enumerate(self._point_annotations):
            visible = index < len(physical)
            annotation.set_visible(visible)
            if visible:
                annotation.set_position((physical[index][0] + 0.015 * self._x_span(), physical[index][1]))
        zero_visible = self._zero_point is not None
        self._zero_marker.set_visible(zero_visible)
        self._zero_annotation.set_visible(zero_visible)
        if zero_visible:
            zero = self._physical_point(self._zero_point)
            self._zero_marker.set_offsets([zero])
            self._zero_annotation.set_position((zero[0] + 0.015 * self._x_span(), zero[1]))
        else:
            self._zero_marker.set_offsets(np.empty((0, 2)))
        self.canvas.draw_idle()

    def _x_span(self):
        return max(float(np.ptp(self.x)), 1.0)

    def _calibration(self):
        if len(self._points) != 2:
            raise ValueError("请先在 XY 切片上选择 P1 和 P2。")
        target = float(self.distance_input.value())
        if not np.isfinite(target) or target <= 0:
            raise ValueError("实际间距必须是有限的正数。")
        from bandscope.processing.momentum_calibration import calibrate_momentum_axes

        return calibrate_momentum_axes(
            self.x,
            self.y,
            self.point_a,
            self.point_b,
            target,
            unit=self.unit_edit.text().strip(),
            zero_point=self.zero_point,
        )

    def _refresh_measurement(self, *, reset_target=False):
        if len(self._points) != 2:
            self.source_distance_label.setText("–")
            self.scale_label.setText("–")
            return
        try:
            result = self._calibration()
        except (TypeError, ValueError) as exc:
            self.source_distance_label.setText("–")
            self.scale_label.setText("–")
            self._set_status(str(exc), error=True)
            return
        if self._status_error:
            self._set_status("")
        source = float(result.source_distance)
        unit = self.unit_edit.text().strip()
        self.source_distance_label.setText(f"{source:.7g} {unit}".rstrip())
        self.scale_label.setText(f"{float(result.scale):.7g} ×")
        if reset_target and not self._distance_touched:
            self.distance_input.blockSignals(True)
            self.distance_input.setValue(min(max(source, 1e-12), 1e12))
            self.distance_input.blockSignals(False)
            self.scale_label.setText(f"{float(self.distance_input.value()) / source:.7g} ×")

    def _on_slice_changed(self, *_args):
        self._invalidate_application()
        self._refresh_slice()

    def _refresh_slice(self):
        energy_index = self.energy_index
        scan_index = self.scan_index
        values = np.asarray(self.raw_data[:, :, energy_index, scan_index], dtype=np.float64).T
        self.image.set_array(np.ma.masked_invalid(values))
        finite = values[np.isfinite(values)]
        low = float(finite.min()) if finite.size else 0.0
        high = float(finite.max()) if finite.size else 1.0
        self.image.set_clim(low, high if high > low else low + 1.0)
        energy_unit = str(self.core.coord_units.get("E") or "")
        self.energy_value_label.setText(
            self._slice_value_text(
                self.energy, self.energy_slider, energy_index, energy_unit
            )
        )
        scan_unit = str(getattr(self.core, "scan_unit", None) or self.core.coord_units.get("delay") or "")
        self.scan_value_label.setText(
            self._slice_value_text(self.scan, self.scan_slider, scan_index, scan_unit)
        )
        show_scan = self.raw_data.shape[3] > 1
        for widget in self.scan_widgets:
            widget.setVisible(show_scan)
        x_unit = str(self.core.coord_units.get("X") or "")
        y_unit = str(self.core.coord_units.get("Y") or "")
        self.axes.set_xlabel(f"Kx ({x_unit})" if x_unit else "Kx")
        self.axes.set_ylabel(f"Ky ({y_unit})" if y_unit else "Ky")
        self.canvas.draw_idle()

    @staticmethod
    def _slice_value_text(coordinates, slider, index, unit):
        text = f"中心 {coordinates[index]:.5g} {unit} · {index + 1}/{len(coordinates)}"
        if slider.interval.length > 0.0:
            low, up = slider.selected_indices()
            text += f" · 端点 {low + 1}–{up + 1}"
        return text.strip()

    def _on_distance_changed(self, _value):
        self._distance_touched = True
        self._on_settings_changed()

    def _on_settings_changed(self, *_args):
        self._invalidate_application()
        if len(self._points) == 2:
            self._refresh_measurement()

    def _invalidate_application(self):
        was_applied = self._applied
        self._applied = False
        self._saved = False
        self.save_button.setEnabled(False)
        if was_applied:
            self._set_status("设置已更改，请重新应用定标或零点后再保存。")

    def _request_apply(self):
        try:
            result = self._calibration()
        except (TypeError, ValueError) as exc:
            self._set_status(str(exc), error=True)
            return
        self._invalidate_application()
        self._set_status("正在应用定标…")
        self.apply_requested.emit(
            tuple(float(value) for value in result.point_a),
            tuple(float(value) for value in result.point_b),
            float(result.target_distance),
            str(result.unit),
        )

    def _request_zero_apply(self):
        if self.zero_point is None:
            self._set_status("请先在 XY 切片上选择 K0。", error=True)
            return
        from bandscope.processing.momentum_calibration import set_momentum_zero

        try:
            set_momentum_zero(self.x, self.y, self.zero_point)
        except (TypeError, ValueError) as exc:
            self._set_status(str(exc), error=True)
            return
        self._invalidate_application()
        self._set_status("正在仅应用零点，保留当前定标比例…")
        self.zero_apply_requested.emit(tuple(float(value) for value in self.zero_point))

    def _request_save(self):
        if self.save_button.isEnabled():
            self._set_status("正在保存完整数据体…")
            self.save_requested.emit()

    def _adopt_core(self, core):
        if not hasattr(core, "raw_data"):
            core = SnapshotCalibrationData(core)
        raw_data = np.asarray(core.raw_data)
        if raw_data.ndim != 4 or raw_data.shape != self.raw_data.shape:
            raise ValueError("定标后的 canonical 数据维度发生变化。")
        x = self._coordinates("X", raw_data.shape[0], core=core)
        y = self._coordinates("Y", raw_data.shape[1], core=core)
        energy = self._coordinates("E", raw_data.shape[2], core=core)
        scan = self._coordinates("delay", raw_data.shape[3], core=core)
        self.core = core
        self.snapshot = getattr(core, "snapshot", core)
        self.raw_data = raw_data
        self.x = x
        self.y = y
        self.energy = energy
        self.scan = scan

        self.image.remove()
        x_edges = axis_edges(self.x)
        y_edges = axis_edges(self.y)
        values = np.asarray(
            self.raw_data[:, :, self.energy_index, self.scan_index], dtype=np.float64
        ).T
        self.image = self.axes.pcolormesh(
            x_edges,
            y_edges,
            np.ma.masked_invalid(values),
            cmap="magma",
            shading="auto",
            rasterized=True,
        )
        self.axes.set_xlim(float(np.min(x_edges)), float(np.max(x_edges)))
        self.axes.set_ylim(float(np.min(y_edges)), float(np.max(y_edges)))
        self._refresh_slice()
        self._refresh_point_labels()
        self._refresh_zero()
        self._refresh_measurement()

    def set_applied(self, success: bool, message: str = "", snapshot=None, core=None):
        target = snapshot if snapshot is not None else core
        if success and target is not None:
            self._adopt_core(target)
        self._applied = bool(success)
        self._saved = False
        self.save_button.setEnabled(self._applied)
        self._set_status(
            message or ("定标已应用，可保存完整数据体。" if success else "应用失败，请检查选点与实际间距。"),
            error=not success,
        )

    def set_saved(self, success: bool, message: str = ""):
        self._saved = bool(success)
        self._set_status(
            message or ("完整数据体已保存。" if success else "保存失败，数据体尚未导出。"),
            error=not success,
        )

    def _set_status(self, message, *, error=False):
        self._status_error = bool(error)
        self.status_label.setText(str(message))
        self.status_label.setStyleSheet(
            f"color: {theme.DANGER if error else theme.TEXT_2}; background: transparent;"
        )


class EnergyCalibrationDialog(QDialog):
    apply_requested = pyqtSignal(float, float, float, str)
    zero_apply_requested = pyqtSignal(float)
    save_requested = pyqtSignal()

    def __init__(self, snapshot, *, plane="XZ", normal_index=0, scan_index=0, parent=None):
        super().__init__(parent)
        self.snapshot = snapshot
        self.core = (
            snapshot if isinstance(snapshot, SnapshotCalibrationData) else SnapshotCalibrationData(snapshot)
        )
        core = self.core
        self.raw_data = np.asarray(core.raw_data)
        if self.raw_data.ndim != 4 or any(length < 1 for length in self.raw_data.shape):
            raise ValueError("能量定标需要非空的 canonical [X, Y, E, T] 数据体。")
        self.x = self._coordinates("X", self.raw_data.shape[0])
        self.y = self._coordinates("Y", self.raw_data.shape[1])
        self.energy = self._coordinates("E", self.raw_data.shape[2])
        self.scan = self._coordinates("delay", self.raw_data.shape[3])
        plane = str(plane).upper()
        if plane not in {"XZ", "YZ"}:
            raise ValueError("能量定标切面必须是 XZ 或 YZ。")
        self._plane = plane
        self._normal_indices = {
            "XZ": self._bounded_index(normal_index, self.raw_data.shape[1]),
            "YZ": self._bounded_index(normal_index, self.raw_data.shape[0]),
        }
        energy_length = self.raw_data.shape[2]
        self._reference_index = float(min(energy_length // 3, energy_length - 1))
        self._second_index = float(min(max((2 * energy_length) // 3, 1), energy_length - 1))
        self._zero_index = None
        self._dragging_line = None
        self._applied = False
        self._saved = False
        self._status_error = False

        self.setWindowTitle("能量两点间距定标")
        self.setModal(False)
        self.resize(960, 740)
        self.setMinimumSize(680, 620)

        root = QVBoxLayout(self)
        root.setContentsMargins(18, 16, 18, 16)
        root.setSpacing(10)
        self.title_label = QLabel("能量两点间距定标", self)
        self.title_label.setStyleSheet(theme.card_title_qss())
        root.addWidget(self.title_label)
        self.subtitle_label = QLabel(
            "在 XZ 或 YZ 切片上拖动 E1、E2 确定目标间距，可选择独立 E0 水平线作为能量零点；按逻辑索引重新生成均匀能量坐标，不改变强度数据。",
            self,
        )
        self.subtitle_label.setWordWrap(True)
        self.subtitle_label.setStyleSheet(theme.field_label_qss())
        root.addWidget(self.subtitle_label)

        self.splitter = QSplitter(Qt.Horizontal, self)
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_plot(scan_index))
        self.side_panel = QWidget(self.splitter)
        side_layout = QVBoxLayout(self.side_panel)
        side_layout.setContentsMargins(0, 0, 0, 0)
        side_layout.setSpacing(8)
        self.controls = self._build_controls(scan_index)
        self.scroll_area = QScrollArea(self.side_panel)
        self.scroll_area.setWidgetResizable(True)
        self.scroll_area.setFrameShape(QFrame.NoFrame)
        self.scroll_area.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.scroll_area.setWidget(self.controls)
        side_layout.addWidget(self.scroll_area, 1)
        self.action_area = self._build_action_area(self.side_panel)
        side_layout.addWidget(self.action_area)
        self.side_panel.setMinimumWidth(292)
        self.side_panel.setMaximumWidth(356)
        self.splitter.addWidget(self.side_panel)
        self.splitter.setStretchFactor(0, 1)
        self.splitter.setStretchFactor(1, 0)
        self.splitter.setSizes([600, 316])
        root.addWidget(self.splitter, 1)

        self.status_label = QLabel("", self)
        self.status_label.setWordWrap(True)
        self.status_label.setMinimumHeight(20)
        root.addWidget(self.status_label)
        action_row = QHBoxLayout()
        action_row.addStretch(1)
        self.close_button = QPushButton("关闭", self)
        self.close_button.setAccessibleName("关闭能量定标")
        self.close_button.clicked.connect(self.reject)
        action_row.addWidget(self.close_button)
        root.addLayout(action_row)

        self._connect_changes()
        self._apply_theme()
        self._refresh_slice()
        self._refresh_reference_lines()
        self._refresh_measurement()
        theme.changed.connect(self._on_theme_changed)
        self.destroyed.connect(self._disconnect_theme)

    def _coordinates(self, role, length, core=None):
        source = self.core if core is None else core
        values = source.coords.get(role)
        if values is None:
            values = np.arange(length, dtype=np.float64)
        values = np.asarray(values, dtype=np.float64).reshape(-1)
        if values.size != length or not np.isfinite(values).all():
            raise ValueError(f"{role} 坐标与数据维度不匹配或包含非有限值。")
        return values

    @staticmethod
    def _bounded_index(value, length):
        return max(0, min(int(value), int(length) - 1))

    def _unit(self, role):
        return str((getattr(self.core, "coord_units", None) or {}).get(role) or "")

    def _scan_unit(self):
        return str(getattr(self.core, "scan_unit", None) or self._unit("delay"))

    @property
    def plane(self):
        return self._plane

    @property
    def normal_axis(self):
        return "Y" if self._plane == "XZ" else "X"

    @property
    def normal_coordinates(self):
        return self.y if self._plane == "XZ" else self.x

    @property
    def momentum_axis(self):
        return "X" if self._plane == "XZ" else "Y"

    @property
    def momentum_coordinates(self):
        return self.x if self._plane == "XZ" else self.y

    @property
    def normal_index(self):
        return int(self.normal_slider.value())

    @property
    def scan_index(self):
        return int(self.scan_slider.value())

    @property
    def reference_index(self):
        return float(self._reference_index)

    @property
    def second_index(self):
        return float(self._second_index)

    @property
    def zero_index(self):
        return float(self._zero_index) if self._zero_index is not None else None

    def _slice_array(self, plane, normal_index, scan_index):
        if plane == "XZ":
            values = self.raw_data[:, normal_index, :, scan_index]
        else:
            values = self.raw_data[normal_index, :, :, scan_index]
        return np.asarray(values, dtype=np.float64).T

    @property
    def current_slice(self):
        return self._slice_array(self._plane, self.normal_index, self.scan_index)

    def _build_plot(self, scan_index):
        card = QFrame(self)
        card.setObjectName("energyCalibrationPlotCard")
        self.plot_card = card
        layout = QVBoxLayout(card)
        layout.setContentsMargins(8, 8, 8, 8)
        self.figure = Figure(figsize=(5.8, 4.8), dpi=100, constrained_layout=True)
        self.canvas = FigureCanvas(self.figure)
        self.canvas.setMinimumSize(340, 320)
        self.canvas.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.canvas.setFocusPolicy(Qt.ClickFocus)
        self.canvas.setAccessibleName("能量定标切片与参考线画布")
        self.axes = self.figure.add_subplot(111)
        normal_index = self._normal_indices[self._plane]
        scan_index = self._bounded_index(scan_index, self.raw_data.shape[3])
        initial_values = self._slice_array(self._plane, normal_index, scan_index)
        self.image = self._create_image(initial_values)
        self._line_transform = blended_transform_factory(self.axes.transAxes, self.axes.transData)
        self.zero_line, self.zero_handle, self.zero_annotation = self._create_line_artists(
            "E0", "#54D6FF", "#17191C", "D"
        )
        self.reference_line, self.reference_handle, self.reference_annotation = self._create_line_artists(
            "E1", "#FFFFFF", "#17191C", "o"
        )
        self.second_line, self.second_handle, self.second_annotation = self._create_line_artists(
            "E2", "#17191C", "#FFFFFF", "s"
        )
        self._line_artists = {
            "zero": (self.zero_line, self.zero_handle, self.zero_annotation),
            "reference": (self.reference_line, self.reference_handle, self.reference_annotation),
            "second": (self.second_line, self.second_handle, self.second_annotation),
        }
        self.canvas.mpl_connect("button_press_event", self._on_canvas_press)
        self.canvas.mpl_connect("motion_notify_event", self._on_canvas_motion)
        self.canvas.mpl_connect("button_release_event", self._on_canvas_release)
        layout.addWidget(self.canvas)
        return card

    def _create_image(self, values):
        return self.axes.pcolormesh(
            axis_edges(self.momentum_coordinates),
            axis_edges(self.energy),
            np.ma.masked_invalid(values),
            cmap="magma",
            shading="auto",
            rasterized=True,
            zorder=1,
        )

    def _create_line_artists(self, name, color, edge, marker):
        line, = self.axes.plot(
            [-0.055, 1.065],
            [0.0, 0.0],
            transform=self._line_transform,
            color=color,
            linewidth=1.35,
            linestyle=(0, (5, 4)),
            clip_on=False,
            zorder=20,
        )
        line.set_path_effects([
            path_effects.withStroke(linewidth=2.5, foreground=edge, alpha=0.9)
        ])
        handle, = self.axes.plot(
            [1.045],
            [0.0],
            transform=self._line_transform,
            linestyle="None",
            marker=marker,
            markersize=8.5,
            markerfacecolor=color,
            markeredgecolor=edge,
            markeredgewidth=1.4,
            clip_on=False,
            zorder=22,
        )
        annotation = self.axes.text(
            0.025,
            0.5,
            name,
            transform=self.axes.transAxes,
            color=theme.TEXT_1,
            fontsize=9,
            fontweight="bold",
            ha="left",
            va="center",
            clip_on=True,
            bbox={
                "boxstyle": "round,pad=0.2",
                "facecolor": theme.BG_1,
                "edgecolor": theme.BORDER_HEX,
                "linewidth": 0.6,
                "alpha": 0.88,
            },
            zorder=21,
        )
        return line, handle, annotation

    def _build_controls(self, scan_index):
        panel = QWidget(self.splitter)
        panel.setMinimumWidth(286)
        layout = QVBoxLayout(panel)
        layout.setContentsMargins(12, 4, 4, 4)
        layout.setSpacing(9)

        self.slice_title_label = QLabel("切片", panel)
        self.slice_title_label.setStyleSheet(theme.section_label_qss())
        layout.addWidget(self.slice_title_label)
        plane_form = QFormLayout()
        plane_form.setHorizontalSpacing(10)
        self.plane_combo = QComboBox(panel)
        self.plane_combo.addItems(["XZ", "YZ"])
        self.plane_combo.setCurrentText(self._plane)
        self.plane_combo.setAccessibleName("能量定标切面")
        self.plane_combo.setFixedHeight(31)
        plane_form.addRow("切面", self.plane_combo)
        layout.addLayout(plane_form)

        normal_header = QHBoxLayout()
        self.normal_title_label = QLabel(panel)
        normal_header.addWidget(self.normal_title_label)
        normal_header.addStretch(1)
        self.normal_value_label = QLabel(panel)
        self.normal_value_label.setStyleSheet(theme.slider_value_qss())
        normal_header.addWidget(self.normal_value_label)
        layout.addLayout(normal_header)
        self.normal_slider = self._make_normal_slider(panel)
        layout.addWidget(self.normal_slider)

        scan_header = QHBoxLayout()
        self.scan_title_label = QLabel(getattr(self.core, "scan_name", "扫描帧"), panel)
        scan_header.addWidget(self.scan_title_label)
        scan_header.addStretch(1)
        self.scan_value_label = QLabel(panel)
        self.scan_value_label.setStyleSheet(theme.slider_value_qss())
        scan_header.addWidget(self.scan_value_label)
        layout.addLayout(scan_header)
        self.scan_slider = CalibrationSliceSlider(
            "delay",
            self.scan,
            label=getattr(self.core, "scan_name", "扫描帧"),
            unit=self._scan_unit(),
            source=(getattr(self.core, "coord_sources", None) or {}).get("delay", "index"),
            index=self._bounded_index(scan_index, self.raw_data.shape[3]),
            parent=panel,
        )
        self.scan_slider.setAccessibleName("能量定标扫描帧区间")
        layout.addWidget(self.scan_slider)
        self.scan_widgets = [self.scan_title_label, self.scan_value_label, self.scan_slider]
        self.slice_hint_label = QLabel(
            "预览取区间中心最近的采样切片，不做区间平均或求和；分离端点不会混合强度。",
            panel,
        )
        self.slice_hint_label.setWordWrap(True)
        self.slice_hint_label.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.slice_hint_label)

        self.separator = QFrame(panel)
        self.separator.setFrameShape(QFrame.HLine)
        self.separator.setStyleSheet(f"color: {theme.BORDER_HEX};")
        layout.addWidget(self.separator)

        self.lines_title_label = QLabel("能量参考线与零点", panel)
        self.lines_title_label.setStyleSheet(theme.section_label_qss())
        layout.addWidget(self.lines_title_label)
        self.line_hint_label = QLabel(
            "拖动图内水平虚线或右侧图外手柄调整 E1／E2；未选择 E0 时仍以 E1 为零点。",
            panel,
        )
        self.line_hint_label.setWordWrap(True)
        self.line_hint_label.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.line_hint_label)
        self.reference_value_label = QLabel(panel)
        self.second_value_label = QLabel(panel)
        for label in (self.reference_value_label, self.second_value_label):
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            label.setWordWrap(True)
            label.setStyleSheet(theme.slider_value_qss())
            layout.addWidget(label)

        zero_header = QHBoxLayout()
        self.zero_title_label = QLabel("能量零点（可选）", panel)
        self.zero_title_label.setStyleSheet(theme.section_label_qss())
        zero_header.addWidget(self.zero_title_label)
        zero_header.addStretch(1)
        self.zero_button = QPushButton("图上选线", panel)
        self.zero_button.setAccessibleName("选择能量零点线")
        self.zero_button.setCheckable(True)
        self.clear_zero_button = QPushButton("清除", panel)
        self.clear_zero_button.setAccessibleName("清除能量零点线")
        self.clear_zero_button.setEnabled(False)
        zero_header.addWidget(self.zero_button)
        zero_header.addWidget(self.clear_zero_button)
        layout.addLayout(zero_header)
        self.zero_hint_label = QLabel(
            "点击“图上选线”后单击目标能量位置；「仅应用零点」只平移坐标，不改变当前定标比例。", panel
        )
        self.zero_hint_label.setWordWrap(True)
        self.zero_hint_label.setStyleSheet(theme.field_label_qss())
        layout.addWidget(self.zero_hint_label)
        self.zero_value_label = QLabel(panel)
        self.zero_value_label.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.zero_value_label.setWordWrap(True)
        self.zero_value_label.setStyleSheet(theme.slider_value_qss())
        layout.addWidget(self.zero_value_label)

        self.flip_checkbox = QCheckBox("翻转能量方向（垂直）", panel)
        self.flip_checkbox.setAccessibleName("翻转能量图像方向")
        layout.addWidget(self.flip_checkbox)

        measurement_form = QFormLayout()
        measurement_form.setHorizontalSpacing(10)
        measurement_form.setVerticalSpacing(7)
        self.source_spacing_label = QLabel("–", panel)
        self.scale_label = QLabel("–", panel)
        for label in (self.source_spacing_label, self.scale_label):
            label.setTextInteractionFlags(Qt.TextSelectableByMouse)
            label.setStyleSheet(theme.slider_value_qss())
        measurement_form.addRow("逻辑间距", self.source_spacing_label)
        measurement_form.addRow("定标比例", self.scale_label)
        self.spacing_input = QDoubleSpinBox(panel)
        self.spacing_input.setAccessibleName("两点目标能量间距")
        self.spacing_input.setRange(1e-12, 1e12)
        self.spacing_input.setDecimals(9)
        self.spacing_input.setSingleStep(0.1)
        self.spacing_input.setValue(1.0)
        self.spacing_input.setButtonSymbols(QDoubleSpinBox.NoButtons)
        self.spacing_input.setKeyboardTracking(False)
        self.spacing_input.setStyleSheet(theme.value_input_qss())
        self.spacing_input.setFixedHeight(31)
        measurement_form.addRow("目标间距", self.spacing_input)
        self.unit_edit = QLineEdit(self._unit("E") or "eV", panel)
        self.unit_edit.setAccessibleName("能量间距单位")
        self.unit_edit.setPlaceholderText("例如 eV")
        self.unit_edit.setStyleSheet(theme.value_input_qss())
        self.unit_edit.setFixedHeight(31)
        measurement_form.addRow("单位", self.unit_edit)
        layout.addLayout(measurement_form)
        layout.addStretch(1)
        return panel

    def _make_normal_slider(self, parent):
        axis = self.normal_axis
        return CalibrationSliceSlider(
            axis,
            self.normal_coordinates,
            label=axis,
            unit=self._unit(axis),
            source=(getattr(self.core, "coord_sources", None) or {}).get(axis, "index"),
            index=self._normal_indices[self._plane],
            parent=parent,
        )

    def _build_action_area(self, parent):
        area = QFrame(parent)
        area.setObjectName("energyCalibrationActionArea")
        layout = QVBoxLayout(area)
        layout.setContentsMargins(12, 8, 4, 4)
        layout.setSpacing(8)
        self.apply_button = QPushButton("应用定标", area)
        self.apply_button.setAccessibleName("应用能量定标")
        self.apply_button.setToolTip("以 E1–E2 为目标间距、可选 E0 为零点重新生成均匀能量坐标")
        self.apply_zero_button = QPushButton("仅应用零点", area)
        self.apply_zero_button.setAccessibleName("仅应用能量零点")
        self.apply_zero_button.setToolTip("只平移当前能量轴使 E0 为零，保留当前比例、采样间距与单位")
        self.apply_zero_button.setEnabled(False)
        self.save_button = QPushButton("保存数据体…", area)
        self.save_button.setAccessibleName("保存能量定标数据体")
        self.save_button.setToolTip("应用成功后，导出包含完整强度与坐标元数据的 .mat 或 .npz")
        self.save_button.setEnabled(False)
        layout.addWidget(self.apply_button)
        layout.addWidget(self.apply_zero_button)
        layout.addWidget(self.save_button)
        return area

    def _connect_changes(self):
        self.plane_combo.currentTextChanged.connect(self._on_plane_changed)
        self.normal_slider.intervalChanged.connect(self._on_slice_changed)
        self.scan_slider.intervalChanged.connect(self._on_slice_changed)
        self.flip_checkbox.toggled.connect(self._on_flip_changed)
        self.spacing_input.valueChanged.connect(self._on_settings_changed)
        self.unit_edit.textChanged.connect(self._on_settings_changed)
        self.zero_button.toggled.connect(self._on_zero_mode_toggled)
        self.clear_zero_button.clicked.connect(self.clear_zero)
        self.apply_button.clicked.connect(self._request_apply)
        self.apply_zero_button.clicked.connect(self._request_zero_apply)
        self.save_button.clicked.connect(self._request_save)

    def _apply_theme(self):
        self.setStyleSheet(
            f"QDialog {{ background: {theme.BG_2}; color: {theme.TEXT_1}; }}"
            f"QLabel {{ color: {theme.TEXT_1}; }}"
            f"QComboBox {{ color: {theme.TEXT_1}; background: {theme.BG_1};"
            f"border: 1px solid {theme.BORDER_HEX}; border-radius: 5px; padding: 0 8px; }}"
            f"QComboBox QAbstractItemView {{ color: {theme.TEXT_1}; background: {theme.BG_3};"
            f"selection-background-color: {theme.BG_4}; }}"
            f"QCheckBox {{ color: {theme.TEXT_2}; background: transparent; }}"
        )
        self.title_label.setStyleSheet(theme.card_title_qss())
        for label in (
            self.subtitle_label, self.slice_hint_label, self.line_hint_label, self.zero_hint_label
        ):
            label.setStyleSheet(theme.field_label_qss())
        for label in (self.slice_title_label, self.lines_title_label, self.zero_title_label):
            label.setStyleSheet(theme.section_label_qss())
        for label in (
            self.normal_value_label,
            self.scan_value_label,
            self.reference_value_label,
            self.second_value_label,
            self.zero_value_label,
            self.source_spacing_label,
            self.scale_label,
        ):
            label.setStyleSheet(theme.slider_value_qss())
        self.separator.setStyleSheet(f"color: {theme.BORDER_HEX};")
        self.plot_card.setStyleSheet(
            f"QFrame#energyCalibrationPlotCard {{ background: {theme.BG_1};"
            f"border: 1px solid {theme.BORDER_HEX}; border-radius: 8px; }}"
        )
        self.action_area.setStyleSheet(
            f"QFrame#energyCalibrationActionArea {{ background: {theme.BG_2};"
            f"border-top: 1px solid {theme.BORDER_HEX}; }}"
        )
        for button in (
            self.zero_button, self.clear_zero_button, self.apply_zero_button,
            self.close_button, self.save_button,
        ):
            theme.style_push_button(button, "secondary")
        self.zero_button.setStyleSheet(
            self.zero_button.styleSheet()
            + f"QPushButton:checked {{ background: {theme.ACCENT_SOFT}; color: {theme.ACCENT};"
            f"border: 1px solid {theme.ACCENT}; }}"
        )
        theme.style_push_button(self.apply_button, "primary")
        self.spacing_input.setStyleSheet(theme.value_input_qss())
        self.unit_edit.setStyleSheet(theme.value_input_qss())
        self.figure.set_facecolor(theme.BG_1)
        self.axes.set_facecolor(theme.CANVAS_BG)
        self.axes.tick_params(colors=theme.TEXT_2, labelsize=9)
        self.axes.xaxis.label.set_color(theme.TEXT_2)
        self.axes.yaxis.label.set_color(theme.TEXT_2)
        for spine in self.axes.spines.values():
            spine.set_color(theme.BORDER_HEX)
        for annotation in (self.zero_annotation, self.reference_annotation, self.second_annotation):
            annotation.set_color(theme.TEXT_1)
            annotation.set_bbox({
                "boxstyle": "round,pad=0.2",
                "facecolor": theme.BG_1,
                "edgecolor": theme.BORDER_HEX,
                "linewidth": 0.6,
                "alpha": 0.88,
            })
        self.normal_slider.update()
        self.scan_slider.update()
        self._set_status(self.status_label.text(), error=self._status_error)
        self.canvas.draw_idle()

    def _on_theme_changed(self, _name):
        if not sip.isdeleted(self):
            self._apply_theme()

    def _disconnect_theme(self, *_args):
        theme.changed.disconnect(self._on_theme_changed)

    def _on_plane_changed(self, plane):
        plane = str(plane).upper()
        if plane == self._plane:
            return
        self._normal_indices[self._plane] = self.normal_index
        self._plane = plane
        self.normal_slider.rebind(
            self.normal_axis,
            self.normal_coordinates,
            label=self.normal_axis,
            unit=self._unit(self.normal_axis),
            source=(getattr(self.core, "coord_sources", None) or {}).get(self.normal_axis, "index"),
            index=self._normal_indices[self._plane],
        )
        self._invalidate_application()
        self._rebuild_image()
        self._refresh_slice()

    def _on_slice_changed(self, *_args):
        self._normal_indices[self._plane] = self.normal_index
        self._invalidate_application()
        self._refresh_slice()

    def _on_flip_changed(self, _checked):
        self._invalidate_application()
        self._apply_flip()
        self._refresh_reference_lines()
        self.canvas.draw_idle()

    def _apply_flip(self):
        edges = axis_edges(self.energy)
        low = float(np.min(edges))
        high = float(np.max(edges))
        if self.flip_checkbox.isChecked():
            self.axes.set_ylim(high, low)
        else:
            self.axes.set_ylim(low, high)

    def _rebuild_image(self):
        self.image.remove()
        self.image = self._create_image(self.current_slice)
        edges = axis_edges(self.momentum_coordinates)
        self.axes.set_xlim(float(np.min(edges)), float(np.max(edges)))
        self._apply_flip()
        self._refresh_reference_lines()
        self.canvas.draw_idle()

    def _refresh_slice(self):
        normal_index = self.normal_index
        scan_index = self.scan_index
        values = self.current_slice
        self.image.set_array(np.ma.masked_invalid(values))
        finite = values[np.isfinite(values)]
        low = float(finite.min()) if finite.size else 0.0
        high = float(finite.max()) if finite.size else 1.0
        self.image.set_clim(low, high if high > low else low + 1.0)
        axis = self.normal_axis
        self.normal_title_label.setText(f"{axis} 切片")
        self.normal_value_label.setText(
            self._slice_value_text(self.normal_coordinates, self.normal_slider, normal_index, self._unit(axis))
        )
        self.scan_value_label.setText(
            self._slice_value_text(self.scan, self.scan_slider, scan_index, self._scan_unit())
        )
        for widget in self.scan_widgets:
            widget.setVisible(self.raw_data.shape[3] > 1)
        momentum_axis = self.momentum_axis
        momentum_unit = self._unit(momentum_axis)
        energy_unit = self._unit("E")
        self.axes.set_xlabel(
            f"{momentum_axis} ({momentum_unit})" if momentum_unit else momentum_axis
        )
        self.axes.set_ylabel(f"E ({energy_unit})" if energy_unit else "E")
        self.canvas.draw_idle()

    @staticmethod
    def _slice_value_text(coordinates, slider, index, unit):
        text = f"中心 {coordinates[index]:.5g} {unit} · {index + 1}/{len(coordinates)}"
        if slider.interval.length > 0.0:
            low, up = slider.selected_indices()
            text += f" · 端点 {low + 1}–{up + 1}"
        return text.strip()

    def _physical_energy(self, logical_index):
        return float(self.core.logical_to_physical("E", logical_index, clamp=False))

    def _logical_energy(self, physical_value):
        value = float(self.core.physical_to_logical("E", physical_value, clamp=True))
        return min(max(value, 0.0), float(self.raw_data.shape[2] - 1))

    def set_reference_index(self, value):
        self._set_line_index("reference", value)

    def set_second_index(self, value):
        self._set_line_index("second", value)

    def set_zero_index(self, value):
        self._set_line_index("zero", value)

    def clear_zero(self):
        if self._zero_index is None:
            return
        self._zero_index = None
        if self._dragging_line == "zero":
            self._dragging_line = None
        self._invalidate_application()
        self._refresh_reference_lines()
        self._refresh_measurement()

    def _on_zero_mode_toggled(self, checked):
        self.canvas.setCursor(QCursor(Qt.CrossCursor if checked else Qt.ArrowCursor))
        self.zero_hint_label.setText(
            "正在选择 E0：在图内左键单击目标能量位置，再次点击按钮可取消。"
            if checked
            else "点击“图上选线”后单击目标能量位置；「仅应用零点」只平移坐标，不改变当前定标比例。"
        )

    def _set_line_index(self, name, value):
        value = float(value)
        if not np.isfinite(value):
            return
        value = min(max(value, 0.0), float(self.raw_data.shape[2] - 1))
        attribute = {
            "reference": "_reference_index",
            "second": "_second_index",
            "zero": "_zero_index",
        }[name]
        if getattr(self, attribute) == value:
            return
        setattr(self, attribute, value)
        self._invalidate_application()
        self._refresh_reference_lines()
        self._refresh_measurement()
        self.canvas.draw_idle()

    def _annotation_layout(self, name, physical):
        lower, upper = self.axes.get_ylim()
        span = upper - lower
        fraction = 0.5 if span == 0 else (physical - lower) / span
        if name == "reference":
            above = fraction <= 0.88
        else:
            above = fraction < 0.12
        offset = 0.018 if above else -0.018
        axes_y = min(max(fraction + offset, 0.025), 0.975)
        return (0.025, axes_y), "bottom" if above else "top"

    def _refresh_reference_lines(self):
        for name, logical in (
            ("zero", self._zero_index),
            ("reference", self._reference_index),
            ("second", self._second_index),
        ):
            line, handle, annotation = self._line_artists[name]
            visible = logical is not None
            for artist in (line, handle, annotation):
                artist.set_visible(visible)
            if not visible:
                continue
            physical = self._physical_energy(logical)
            line.set_data([-0.055, 1.065], [physical, physical])
            handle.set_data([1.045], [physical])
            position, vertical_alignment = self._annotation_layout(name, physical)
            annotation.set_position(position)
            annotation.set_verticalalignment(vertical_alignment)
        energy_unit = self._unit("E")
        self.reference_value_label.setText(
            f"E1  逻辑 {self._reference_index:.3f} · {self._physical_energy(self._reference_index):.6g} {energy_unit}".rstrip()
        )
        self.second_value_label.setText(
            f"E2  逻辑 {self._second_index:.3f} · {self._physical_energy(self._second_index):.6g} {energy_unit}".rstrip()
        )
        self.clear_zero_button.setEnabled(self._zero_index is not None)
        self.apply_zero_button.setEnabled(self._zero_index is not None)
        if self._zero_index is None:
            self.zero_value_label.setText("E0  尚未选择（沿用 E1）")
        else:
            self.zero_value_label.setText(
                f"E0  逻辑 {self._zero_index:.3f} · {self._physical_energy(self._zero_index):.6g} {energy_unit}".rstrip()
            )
        self.canvas.draw_idle()

    def _line_at_event(self, event):
        lines = [
            ("reference", self._reference_index),
            ("second", self._second_index),
        ]
        if self._zero_index is not None:
            lines.insert(0, ("zero", self._zero_index))
        handle_hits = []
        for name, logical in lines:
            handle = self._line_artists[name][1]
            x, y = handle.get_transform().transform((1.045, self._physical_energy(logical)))
            distance = float(np.hypot(event.x - x, event.y - y))
            if distance <= 12.0:
                handle_hits.append((distance, name))
        if handle_hits:
            return min(handle_hits, key=lambda item: item[0])[1]
        bounds = self.axes.bbox
        if not bounds.x0 - 35 <= event.x <= bounds.x1 + 55:
            return None
        line_hits = []
        for name, logical in lines:
            _x, y = self.axes.transData.transform((0.0, self._physical_energy(logical)))
            distance = abs(float(event.y - y))
            if distance <= 7.0:
                line_hits.append((distance, name))
        return min(line_hits, key=lambda item: item[0])[1] if line_hits else None

    def _on_canvas_press(self, event):
        if event.button != 1:
            return
        if self.zero_button.isChecked():
            if event.inaxes is self.axes and event.ydata is not None:
                self.set_zero_index(self._logical_energy(event.ydata))
                self.zero_button.setChecked(False)
            return
        self._dragging_line = self._line_at_event(event)
        if self._dragging_line is not None:
            self._drag_line_to_event(event)

    def _on_canvas_motion(self, event):
        if self._dragging_line is not None:
            self._drag_line_to_event(event)

    def _on_canvas_release(self, event):
        if event.button == 1:
            self._dragging_line = None

    def _drag_line_to_event(self, event):
        _x, physical = self.axes.transData.inverted().transform((event.x, event.y))
        self._set_line_index(self._dragging_line, self._logical_energy(physical))

    def _calibration(self):
        target = float(self.spacing_input.value())
        if not np.isfinite(target) or target <= 0:
            raise ValueError("目标能量间距必须是有限的正数。")
        from bandscope.processing.energy_calibration import calibrate_energy_axis

        return calibrate_energy_axis(
            self.energy,
            self._reference_index,
            self._second_index,
            target,
            unit=self.unit_edit.text().strip(),
            zero_index=self.zero_index,
        )

    def _refresh_measurement(self):
        try:
            result = self._calibration()
        except (TypeError, ValueError) as exc:
            self.source_spacing_label.setText("–")
            self.scale_label.setText("–")
            self._set_status(str(exc), error=True)
            return
        if self._status_error:
            self._set_status("")
        self.source_spacing_label.setText(f"{float(result.source_spacing):.7g} 采样")
        unit = self.unit_edit.text().strip()
        self.scale_label.setText(f"{float(result.scale):.7g} {unit}/采样".rstrip())

    def _on_settings_changed(self, *_args):
        self._invalidate_application()
        self._refresh_measurement()

    def _invalidate_application(self):
        was_applied = self._applied
        self._applied = False
        self._saved = False
        self.save_button.setEnabled(False)
        if was_applied:
            self._set_status("设置已更改，请重新应用定标或零点后再保存。")

    def _request_apply(self):
        try:
            result = self._calibration()
        except (TypeError, ValueError) as exc:
            self._set_status(str(exc), error=True)
            return
        self._invalidate_application()
        self._set_status("正在应用定标…")
        self.apply_requested.emit(
            float(result.reference_index),
            float(result.second_index),
            float(result.target_spacing),
            str(result.unit),
        )

    def _request_zero_apply(self):
        if self.zero_index is None:
            self._set_status("请先选择 E0 零点线。", error=True)
            return
        from bandscope.processing.energy_calibration import set_energy_zero

        try:
            set_energy_zero(self.energy, self.zero_index)
        except (TypeError, ValueError) as exc:
            self._set_status(str(exc), error=True)
            return
        self._invalidate_application()
        self._set_status("正在仅应用零点，保留当前定标比例…")
        self.zero_apply_requested.emit(float(self.zero_index))

    def _request_save(self):
        if self.save_button.isEnabled():
            self._set_status("正在保存完整数据体…")
            self.save_requested.emit()

    def _adopt_core(self, core):
        if not hasattr(core, "raw_data"):
            core = SnapshotCalibrationData(core)
        raw_data = np.asarray(core.raw_data)
        if raw_data.ndim != 4 or raw_data.shape != self.raw_data.shape:
            raise ValueError("定标后的 canonical 数据维度发生变化。")
        x = self._coordinates("X", raw_data.shape[0], core=core)
        y = self._coordinates("Y", raw_data.shape[1], core=core)
        energy = self._coordinates("E", raw_data.shape[2], core=core)
        scan = self._coordinates("delay", raw_data.shape[3], core=core)
        self.core = core
        self.snapshot = getattr(core, "snapshot", core)
        self.raw_data = raw_data
        self.x = x
        self.y = y
        self.energy = energy
        self.scan = scan
        self._rebuild_image()
        self._refresh_slice()
        self._refresh_reference_lines()
        self._refresh_measurement()

    def set_applied(self, success: bool, message: str = "", snapshot=None, core=None):
        target = snapshot if snapshot is not None else core
        if success and target is not None:
            self._adopt_core(target)
        self._applied = bool(success)
        self._saved = False
        self.save_button.setEnabled(self._applied)
        self._set_status(
            message or ("定标已应用，可保存完整数据体。" if success else "应用失败，请检查参考线与目标间距。"),
            error=not success,
        )

    def set_saved(self, success: bool, message: str = ""):
        self._saved = bool(success)
        self._set_status(
            message or ("完整数据体已保存。" if success else "保存失败，数据体尚未导出。"),
            error=not success,
        )

    def _set_status(self, message, *, error=False):
        self._status_error = bool(error)
        self.status_label.setText(str(message))
        self.status_label.setStyleSheet(
            f"color: {theme.DANGER if error else theme.TEXT_2}; background: transparent;"
        )


__all__ = ["EnergyCalibrationDialog"]

__all__ = ["CalibrationSliceSlider", "EnergyCalibrationDialog", "MomentumCalibrationDialog"]
