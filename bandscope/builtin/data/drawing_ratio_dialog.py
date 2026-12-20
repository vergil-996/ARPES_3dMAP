"""绘制比例设置对话框（由 ``builtin.data`` 界面层承接）。

四图联动编辑器：3D 缩略图 + XY / XZ / YZ 切片共用唯一一份 :class:``DrawingRatio``。
弹窗内的切片位置滑条与扫描轴滑条只作预览，不改动主界面当前页面的切片位置与扫描帧。
"""
from __future__ import annotations

import math

import numpy as np
from matplotlib.figure import Figure
from PyQt5.QtCore import Qt, QTimer, pyqtSignal
from PyQt5.QtGui import QColor, QPainter, QPen
from PyQt5.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QDoubleSpinBox,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

import bandscope.ui.theme as theme
from bandscope.core import drawing_ratio as ratio_model
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas as FigureCanvas

#: 判定拖动命中边缘的像素容差。
EDGE_HIT_PX = 9.0
#: 拉伸后允许的最小画幅（像素），避免把图拖成零宽。
MIN_BOX_PX = 40.0
#: 橙色对角虚线：只在比例正好等于默认时出现。
DIAGONAL_COLOR = "#FF9F1C"


class SlicePreviewSlider(QWidget):
    """绘制比例对话框内的切片位置预览滑条（单点定位，不改主界面状态）。"""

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
        self.axis_key = str(axis_key)
        self.coordinates = np.asarray(coordinates, dtype=np.float64).reshape(-1)
        if self.coordinates.size == 0:
            self.coordinates = np.arange(1, dtype=np.float64)
        self.label = str(label or axis_key)
        self.unit = str(unit or "")
        self.source = str(source or "file")
        self._index = self._bounded_value(index)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self.slider = QSlider(Qt.Horizontal, self)
        self.slider.setRange(0, max(0, int(self.coordinates.size) - 1))
        self.slider.setValue(self._index)
        self.slider.setAccessibleName(f"{self.label} 切片预览")
        layout.addWidget(self.slider, 1)
        self.value_label = QLabel(self)
        self.value_label.setMinimumWidth(74)
        self.value_label.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        self.value_label.setStyleSheet(f"color: {theme.TEXT_2};")
        layout.addWidget(self.value_label)
        self.slider.valueChanged.connect(self._on_slider_changed)
        self._update_label()

    def _bounded_value(self, value):
        return max(0, min(int(value), max(0, int(self.coordinates.size) - 1)))

    def minimum(self):
        return 0

    def maximum(self):
        return max(0, int(self.coordinates.size) - 1)

    def value(self):
        return self._index

    def selected_indices(self):
        return int(self._index), int(self._index)

    def setValue(self, value):
        bounded = self._bounded_value(value)
        if bounded == self._index and self.slider.value() == bounded:
            return
        self._index = bounded
        self.slider.blockSignals(True)
        self.slider.setValue(bounded)
        self.slider.blockSignals(False)
        self._update_label()
        self.intervalChanged.emit()
        self.valueChanged.emit(bounded)

    def _on_slider_changed(self, value):
        bounded = self._bounded_value(value)
        if bounded == self._index:
            return
        self._index = bounded
        self._update_label()
        self.intervalChanged.emit()
        self.valueChanged.emit(bounded)

    def _update_label(self):
        try:
            coordinate = float(self.coordinates[self._index])
        except Exception:
            coordinate = float(self._index)
        suffix = f" {self.unit}" if self.unit else ""
        self.value_label.setText(f"{coordinate:.6g}{suffix}")


class BoxPreview(QWidget):
    """可拖动旋转的数据体缩略图：线框 + 三张切片位置 + 可选的迷你体渲染。"""

    cameraCommitted = pyqtSignal(float, float)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setMinimumSize(240, 240)
        self.setMouseTracking(True)
        self.setCursor(Qt.OpenHandCursor)
        self._azimuth = 45.0
        self._elevation = 35.264
        self._lengths = (200.0, 200.0, 200.0)
        self._planes = (0.5, 0.5, 0.5)
        self._labels = ("X", "Y", "E")
        self._image = None
        self._projection = None
        self._volume = None
        self._full_shape = None
        self._render_timer = QTimer(self)
        self._render_timer.setSingleShot(True)
        self._render_timer.setInterval(60)
        self._render_timer.timeout.connect(self._render_volume)
        self._drag_origin = None

    # ------------------------------------------------------------------
    # 场景
    # ------------------------------------------------------------------
    def set_scene(self, *, lengths, planes, labels, volume=None, full_shape=None):
        self._lengths = tuple(float(value) for value in lengths)
        self._planes = tuple(float(value) for value in planes)
        self._labels = tuple(str(label) for label in labels)
        if volume is not None:
            self._volume = np.asarray(volume)
            self._full_shape = tuple(int(size) for size in (full_shape or volume.shape)[:3])
        self._render_timer.start()
        self.update()

    def set_angles(self, azimuth, elevation):
        self._azimuth = float(azimuth)
        self._elevation = float(elevation)
        self._render_timer.start()
        self.update()

    def angles(self):
        return self._azimuth, self._elevation

    # ------------------------------------------------------------------
    # 迷你体渲染（无 OpenGL 时自动降级为线框）
    # ------------------------------------------------------------------
    def _render_volume(self):
        self._image = None
        self._projection = None
        if self._volume is None or self._volume.ndim != 3 or self._volume.size == 0:
            self.update()
            return
        try:
            from bandscope.rendering.slice_locator import (
                LocatorFrame,
                downsample_volume,
                render_mini_volume,
            )

            small, strides = downsample_volume(self._volume, max_axis=48, mode="mean")
            if small.size == 0:
                self.update()
                return
            spacing = ratio_model.world_spacing(self._full_shape, self._lengths)
            frame = LocatorFrame(
                origin_index=(0, 0, 0),
                spacing=spacing,
                small_shape=tuple(int(size) for size in small.shape),
                strides=tuple(int(stride) for stride in strides),
                full_shape=self._full_shape,
            )
            size = (max(self.width(), 64), max(self.height(), 64))
            result = render_mini_volume(
                small,
                frame,
                levels_params=(0.0, 50.0, 100.0),
                opacity_mode="linear",
                cmap="magma",
                size_px=size,
                azimuth=self._azimuth,
                elevation=self._elevation,
            )
        except Exception:
            result = None
        if result is not None:
            self._image = result.rgba
            self._projection = result.projection
        self.update()

    # ------------------------------------------------------------------
    # 投影
    # ------------------------------------------------------------------
    def _project(self, points):
        """世界坐标 → 控件像素；没有迷你渲染结果时用自带的平行投影。"""
        points = np.asarray(points, dtype=np.float64).reshape(-1, 3)
        if self._projection is not None:
            pixels = self._projection.project(points)
            return np.asarray(pixels, dtype=np.float64)
        azimuth = math.radians(self._azimuth)
        elevation = math.radians(self._elevation)
        direction = np.array(
            [
                math.cos(elevation) * math.cos(azimuth),
                math.cos(elevation) * math.sin(azimuth),
                math.sin(elevation),
            ]
        )
        up = np.array([0.0, 0.0, 1.0])
        right = np.cross(up, direction)
        norm = float(np.linalg.norm(right))
        right = right / norm if norm > 1e-9 else np.array([1.0, 0.0, 0.0])
        true_up = np.cross(direction, right)
        center = 0.5 * np.asarray(self._lengths, dtype=np.float64)
        relative = points - center
        x = relative @ right
        y = relative @ true_up
        radius = 0.5 * float(np.linalg.norm(self._lengths))
        scale = 0.42 * min(self.width(), self.height()) / max(radius, 1e-9)
        return np.stack(
            [
                self.width() * 0.5 + x * scale,
                self.height() * 0.5 - y * scale,
            ],
            axis=1,
        )

    def _box_corners(self):
        lengths = self._lengths
        return np.array(
            [
                [x, y, z]
                for x in (0.0, lengths[0])
                for y in (0.0, lengths[1])
                for z in (0.0, lengths[2])
            ],
            dtype=np.float64,
        )

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing, True)
        painter.fillRect(self.rect(), QColor(theme.CANVAS_BG))
        if self._image is not None:
            try:
                from PyQt5.QtGui import QImage

                rgba = np.ascontiguousarray(self._image)
                height, width = rgba.shape[0], rgba.shape[1]
                image = QImage(
                    rgba.data, width, height, 4 * width, QImage.Format_RGBA8888
                ).copy()
                painter.drawImage(0, 0, image)
            except Exception:
                pass

        corners = self._box_corners()
        pixels = self._project(corners)
        pen = QPen(QColor(theme.TEXT_2))
        pen.setWidthF(1.2)
        painter.setPen(pen)
        edges = [
            (0, 1), (2, 3), (4, 5), (6, 7),
            (0, 2), (1, 3), (4, 6), (5, 7),
            (0, 4), (1, 5), (2, 6), (3, 7),
        ]
        for start, end in edges:
            painter.drawLine(
                int(pixels[start][0]), int(pixels[start][1]),
                int(pixels[end][0]), int(pixels[end][1]),
            )

        lengths = self._lengths
        planes = self._planes
        accent = QPen(QColor(theme.ACCENT))
        accent.setWidthF(1.6)
        painter.setPen(accent)
        for axis in range(3):
            others = [index for index in range(3) if index != axis]
            position = float(planes[axis]) * float(lengths[axis])
            quad = []
            for first in (0.0, 1.0):
                for second in (0.0, 1.0):
                    point = [0.0, 0.0, 0.0]
                    point[axis] = position
                    point[others[0]] = first * float(lengths[others[0]])
                    point[others[1]] = second * float(lengths[others[1]])
                    quad.append(point)
            quad_pixels = self._project(np.asarray(quad, dtype=np.float64))
            order = (0, 1, 3, 2, 0)
            for index in range(4):
                start, end = quad_pixels[order[index]], quad_pixels[order[index + 1]]
                painter.drawLine(
                    int(start[0]), int(start[1]), int(end[0]), int(end[1])
                )

        label_pen = QPen(QColor(theme.TEXT_1))
        painter.setPen(label_pen)
        for axis in range(3):
            endpoint = [0.0, 0.0, 0.0]
            endpoint[axis] = float(lengths[axis])
            pixel = self._project(np.asarray([endpoint], dtype=np.float64))[0]
            painter.drawText(int(pixel[0]) + 4, int(pixel[1]) - 4, self._labels[axis])

    # ------------------------------------------------------------------
    # 拖动旋转
    # ------------------------------------------------------------------
    def mousePressEvent(self, event):
        if event.button() != Qt.LeftButton:
            super().mousePressEvent(event)
            return
        self._drag_origin = (event.x(), event.y(), self._azimuth, self._elevation)
        self.setCursor(Qt.ClosedHandCursor)

    def mouseMoveEvent(self, event):
        if self._drag_origin is None:
            super().mouseMoveEvent(event)
            return
        origin_x, origin_y, azimuth, elevation = self._drag_origin
        self._azimuth = azimuth + (event.x() - origin_x) * 0.6
        self._elevation = max(-89.0, min(89.0, elevation + (event.y() - origin_y) * 0.6))
        self._render_timer.start()
        self.update()

    def mouseReleaseEvent(self, event):
        if self._drag_origin is None:
            super().mouseReleaseEvent(event)
            return
        self._drag_origin = None
        self.setCursor(Qt.OpenHandCursor)
        self.cameraCommitted.emit(self._azimuth, self._elevation)


class SliceView(QWidget):
    """一张二维切片预览：按数值 aspect 绘制，可拖边拉伸。"""

    stretchRequested = pyqtSignal(str, float)

    def __init__(self, title, horizontal, vertical, parent=None):
        super().__init__(parent)
        self.horizontal = str(horizontal)
        self.vertical = str(vertical)
        self.figure = Figure(figsize=(3.2, 3.0), dpi=100)
        self.figure.set_facecolor(theme.CANVAS_BG)
        self.canvas = FigureCanvas(self.figure)
        self.ax = self.figure.add_subplot(111)
        self.ax.set_facecolor(theme.CANVAS_BG)
        self._diagonal = None
        self._drag = None
        self.canvas.mpl_connect("button_press_event", self._on_press)
        self.canvas.mpl_connect("motion_notify_event", self._on_motion)
        self.canvas.mpl_connect("button_release_event", self._on_release)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        label = QLabel(title, self)
        self._title_label = label
        label.setStyleSheet(theme.field_label_qss())
        layout.addWidget(label)
        layout.addWidget(self.canvas, 1)
        self.setMinimumSize(200, 200)

    def set_image(self, image, extent, aspect, *, diagonal):
        ax = self.ax
        ax.clear()
        ax.set_facecolor(theme.CANVAS_BG)
        ax.imshow(
            np.asarray(image, dtype=np.float64).T,
            cmap="magma", aspect="auto", origin="lower",
            extent=[float(value) for value in extent],
            interpolation="nearest", resample=False,
        )
        ax.set_xlim(float(extent[0]), float(extent[1]))
        ax.set_ylim(float(extent[2]), float(extent[3]))
        if aspect is not None:
            ax.set_aspect(float(aspect), adjustable="box", anchor="C")
        else:
            ax.set_aspect("auto")
        ax.tick_params(colors=theme.TEXT_2, labelsize=7)
        for spine in ax.spines.values():
            spine.set_color(theme.BORDER_HEX)
        self._diagonal = None
        if diagonal:
            self._diagonal = ax.plot(
                [float(extent[0]), float(extent[1])],
                [float(extent[2]), float(extent[3])],
                linestyle="--", linewidth=1.4, color=DIAGONAL_COLOR,
            )
        self.figure.tight_layout(pad=0.6)
        self.canvas.draw_idle()

    def apply_theme(self):
        self._title_label.setStyleSheet(theme.field_label_qss())
        self.figure.set_facecolor(theme.CANVAS_BG)
        self.ax.set_facecolor(theme.CANVAS_BG)
        self.ax.tick_params(colors=theme.TEXT_2, labelsize=7)
        for spine in self.ax.spines.values():
            spine.set_color(theme.BORDER_HEX)
        self.canvas.draw_idle()

    def _on_press(self, event):
        if event.inaxes is not self.ax or event.x is None or event.y is None:
            return
        box = self.ax.bbox
        if abs(event.x - box.x1) <= EDGE_HIT_PX:
            self._drag = ("right", box, float(event.x))
        elif abs(event.y - box.y1) <= EDGE_HIT_PX:
            self._drag = ("top", box, float(event.y))

    def _on_motion(self, event):
        if self._drag is None or event.x is None or event.y is None:
            return
        mode, box, _origin = self._drag
        if mode == "right":
            width = max(MIN_BOX_PX, float(event.x) - float(box.x0))
            factor = width / max(float(box.width), 1.0)
            self.stretchRequested.emit(self.horizontal, factor)
        else:
            height = max(MIN_BOX_PX, float(box.y1) - float(event.y))
            factor = height / max(float(box.height), 1.0)
            self.stretchRequested.emit(self.vertical, factor)

    def _on_release(self, _event):
        self._drag = None


class DrawingRatioDialog(QDialog):
    """绘制比例设置：四个视图联动，状态只有一份。"""

    ratioCommitted = pyqtSignal(object)

    def __init__(self, source, ratio=None, *, parent=None):
        super().__init__(parent)
        self.core = source
        self._default = getattr(source, "default_ratio", None) or ratio_model.source_default(source)
        self._ratio = ratio if isinstance(ratio, ratio_model.DrawingRatio) else (
            ratio_model.DrawingRatio.from_mapping(ratio)
        )
        self._raw = np.asarray(getattr(source, "raw_data", None))
        if self._raw.ndim not in (3, 4) or self._raw.size == 0:
            raise ValueError("绘制比例设置需要非空的三维或四维数据体。")
        self._has_scan = self._raw.ndim == 4 and self._raw.shape[3] > 1
        self._scan_index = 0
        self._lengths = ratio_model.world_lengths(self._ratio, self._default.lengths)

        self.setWindowTitle("绘制比例")
        self.setModal(True)
        self.resize(1080, 760)

        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        title = QLabel("绘制比例", self)
        title.setStyleSheet(theme.card_title_qss())
        root.addWidget(title)
        self.basis_label = QLabel(self)
        self.basis_label.setWordWrap(True)
        self.basis_label.setStyleSheet(theme.field_label_qss())
        root.addWidget(self.basis_label)

        grid = QGridLayout()
        grid.setHorizontalSpacing(10)
        grid.setVerticalSpacing(8)
        self.preview = BoxPreview(self)
        grid.addWidget(self.preview, 0, 0, 2, 1)
        self.slice_views = {
            "XY": SliceView("XY 切片（法向 E）", "X", "Y", self),
            "XZ": SliceView("XZ 切片（法向 Y）", "X", "E", self),
            "YZ": SliceView("YZ 切片（法向 X）", "Y", "E", self),
        }
        grid.addWidget(self.slice_views["XY"], 0, 1)
        grid.addWidget(self.slice_views["XZ"], 0, 2)
        grid.addWidget(self.slice_views["YZ"], 1, 1)
        self.slider_column = QVBoxLayout()
        self.slider_column.setSpacing(6)
        grid.addLayout(self.slider_column, 1, 2)
        root.addLayout(grid, 1)

        self.sliders = {}
        for key, normal in (("XY", "E"), ("XZ", "Y"), ("YZ", "X")):
            slider = SlicePreviewSlider(
                normal, self._coordinates(normal), index=self._midpoint(normal),
                label=normal, unit=self._unit(normal),
                source=self._source(normal), parent=self,
            )
            slider.valueChanged.connect(lambda _value: self._refresh_slices())
            slider.intervalChanged.connect(self._refresh_slices)
            self.sliders[key] = slider
            self.slider_column.addWidget(QLabel(f"{key} 切片位置（{normal} 轴）", self))
            self.slider_column.addWidget(slider)

        self.scan_slider = None
        if self._has_scan:
            self.scan_slider = QSlider(Qt.Horizontal, self)
            self.scan_slider.setRange(0, int(self._raw.shape[3]) - 1)
            self.scan_slider.setValue(0)
            self.scan_slider.valueChanged.connect(self._on_scan_changed)
            self.slider_column.addWidget(QLabel("扫描轴位置（预览）", self))
            self.slider_column.addWidget(self.scan_slider)
        self.slider_column.addStretch(1)

        controls = QHBoxLayout()
        self.ratio_spins = {}
        for axis in ratio_model.AXES:
            controls.addWidget(QLabel(f"{axis} 倍率", self))
            spin = QDoubleSpinBox(self)
            spin.setRange(ratio_model.RATIO_MIN, ratio_model.RATIO_MAX)
            spin.setDecimals(4)
            spin.setSingleStep(0.05)
            spin.setValue(float(getattr(self._ratio, axis.lower())))
            spin.valueChanged.connect(
                lambda value, key=axis: self._on_spin_changed(key, value)
            )
            self.ratio_spins[axis] = spin
            controls.addWidget(spin)
        self.reset_button = QPushButton("恢复默认", self)
        self.reset_button.clicked.connect(self._reset_to_default)
        controls.addWidget(self.reset_button)
        controls.addStretch(1)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.Ok | QDialogButtonBox.Cancel, parent=self
        )
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        controls.addWidget(self.buttons)
        root.addLayout(controls)

        for view in self.slice_views.values():
            view.stretchRequested.connect(self._on_stretch)

        self._sync_spins()
        self._update_basis_label()
        self._refresh_all()
        self.apply_theme()

    def apply_theme(self):
        self.setStyleSheet(f"QDialog {{ background-color: {theme.BG_0}; }}")
        self.basis_label.setStyleSheet(theme.field_label_qss())
        for view in self.slice_views.values():
            view.apply_theme()
        self.preview.update()

    # ------------------------------------------------------------------
    # 数据与坐标
    # ------------------------------------------------------------------
    def _coordinates(self, axis):
        values = (getattr(self.core, "coords", None) or {}).get(axis)
        size = self._axis_size(axis)
        if values is None:
            return np.arange(size, dtype=np.float64)
        array = np.asarray(values, dtype=np.float64).reshape(-1)
        return array if array.size == size else np.arange(size, dtype=np.float64)

    def _axis_size(self, axis):
        index = ratio_model.AXES.index(axis)
        return int(self._raw.shape[index])

    def _unit(self, axis):
        return str((getattr(self.core, "coord_units", None) or {}).get(axis) or "")

    def _source(self, axis):
        return str((getattr(self.core, "coord_sources", None) or {}).get(axis) or "index")

    def _midpoint(self, axis):
        return max(0, (self._axis_size(axis) - 1) // 2)

    def _volume(self):
        if self._raw.ndim == 4:
            return np.asarray(self._raw[..., int(self._scan_index)], dtype=np.float32)
        return np.asarray(self._raw, dtype=np.float32)

    # ------------------------------------------------------------------
    # 状态
    # ------------------------------------------------------------------
    def ratio(self):
        return self._ratio

    def _set_ratio(self, updated):
        if updated == self._ratio:
            return
        self._ratio = updated
        self._lengths = ratio_model.world_lengths(self._ratio, self._default.lengths)
        self._sync_spins()
        self._update_basis_label()
        self._refresh_all()

    def _sync_spins(self):
        for axis, spin in self.ratio_spins.items():
            value = float(getattr(self._ratio, axis.lower()))
            if abs(spin.value() - value) > 1e-12:
                spin.blockSignals(True)
                spin.setValue(value)
                spin.blockSignals(False)

    def _on_spin_changed(self, axis, value):
        try:
            updated = self._ratio.with_axis(axis, ratio_model.snapped_ratio(value))
        except ValueError:
            self._sync_spins()
            return
        self._set_ratio(updated)

    def _on_stretch(self, axis, factor):
        current = float(getattr(self._ratio, axis.lower()))
        try:
            target = ratio_model.snapped_ratio(current * float(factor))
            updated = self._ratio.with_axis(axis, target)
        except ValueError:
            return
        self._set_ratio(updated)

    def _reset_to_default(self):
        self._set_ratio(ratio_model.DrawingRatio())

    def _on_scan_changed(self, value):
        self._scan_index = int(value)
        self._refresh_all()

    # ------------------------------------------------------------------
    # 绘制
    # ------------------------------------------------------------------
    def _update_basis_label(self):
        names = {
            ratio_model.BRANCH_SAME_UNIT: "三轴同单位：按各自物理跨度比例",
            ratio_model.BRANCH_PAIR_AVERAGE: "两轴同单位：这两轴按物理跨度比例，第三轴取两者平均",
            ratio_model.BRANCH_EQUAL: "无单位或单位各不相同：三轴绘制长度相等",
        }
        parts = []
        for item in self._default.axes:
            unit = item.unit or "无单位"
            basis = "物理坐标" if item.physical else "索引回退"
            parts.append(
                f"{item.axis}：{basis}，单位 {unit}，跨度 {item.span:.6g}，"
                f"绘制长度 {item.length:.4g}"
            )
        state = "当前正好是默认比例" if self._ratio.is_default() else "当前已手动拉伸"
        self.basis_label.setText(
            f"默认规则：{names.get(self._default.branch, self._default.branch)}。"
            f"{'；'.join(parts)}。{state}。"
        )

    def _slice_interval(self, key):
        slider = self.sliders[key]
        try:
            low, up = slider.selected_indices()
        except Exception:
            index = slider.value()
            return int(index), int(index)
        return int(low), int(up)

    def _slice_image(self, key):
        volume = self._volume()
        low, up = self._slice_interval(key)
        if key == "XY":
            block = volume[:, :, low:up + 1]
            return block.mean(axis=2), 2
        if key == "XZ":
            block = volume[:, low:up + 1, :]
            return block.mean(axis=1), 1
        block = volume[low:up + 1, :, :]
        return block.mean(axis=0), 0

    def _extent(self, horizontal, vertical):
        first = self._coordinates(horizontal)
        second = self._coordinates(vertical)
        return [float(first[0]), float(first[-1]), float(second[0]), float(second[-1])]

    def _refresh_slices(self):
        coords = getattr(self.core, "coords", None)
        for key, view in self.slice_views.items():
            image, axis = self._slice_image(key)
            aspect = ratio_model.slice_aspect(axis, coords, self._lengths)
            view.set_image(
                image,
                self._extent(view.horizontal, view.vertical),
                aspect,
                diagonal=self._ratio.is_default(),
            )
        self._refresh_preview()

    def _refresh_preview(self):
        planes = []
        for key, normal in (("XY", "E"), ("XZ", "Y"), ("YZ", "X")):
            low, up = self._slice_interval(key)
            size = max(self._axis_size(normal) - 1, 1)
            planes.append(0.5 * (low + up) / size)
        self.preview.set_scene(
            lengths=self._lengths,
            planes=tuple(planes),
            labels=ratio_model.AXES,
            volume=self._volume(),
            full_shape=self._raw.shape[:3],
        )

    def _refresh_all(self):
        self._refresh_slices()

    # ------------------------------------------------------------------
    # 确定
    # ------------------------------------------------------------------
    def accept(self):
        self.ratioCommitted.emit(self._ratio)
        super().accept()
