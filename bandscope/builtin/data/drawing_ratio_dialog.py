"""绘制比例编辑器。三个切片共享轴倍率、独立记忆取样区间，确认只提交比例。"""
from __future__ import annotations

import numpy as np
from PyQt5.QtCore import QEvent, QSize, Qt, QTimer, pyqtSignal
from PyQt5.QtWidgets import (
    QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QSizePolicy,
    QToolButton, QVBoxLayout,
)

from bandscope.builtin.data.drawing_ratio_controls import (
    PreviewSlider, focus_color, interval_icon,
)
from bandscope.builtin.data.drawing_ratio_preview import BoxPreview, RatioDisplay
from bandscope.builtin.data.drawing_ratio_slice import SliceView
from bandscope.core import drawing_ratio as ratio_model
from bandscope.ui import theme, vector_icons
from bandscope.ui.surface_style import FOCUS_RING_RADIUS, FOCUS_RING_WIDTH


# 键保持与三维定位面一致，标签及坐标按实际物理轴显示。
_PLANES = {
    "XY": ("X", "Y", "E"),
    "XZ": ("X", "E", "Y"),
    "YZ": ("Y", "E", "X"),
}
_INDEX = {axis: i for i, axis in enumerate(ratio_model.AXES)}


class DrawingRatioDialog(QDialog):
    ratioCommitted = pyqtSignal(object)

    def __init__(self, source, ratio=None, *, parent=None):
        super().__init__(parent)
        self.core = source
        self._raw = np.asarray(source.raw_data)
        if self._raw.ndim not in (3, 4) or not self._raw.size:
            raise ValueError("绘制比例设置需要非空的三维或四维数据体。")
        self._default = getattr(source, "default_ratio", None) or ratio_model.source_default(source)
        self._ratio = (
            ratio if isinstance(ratio, ratio_model.DrawingRatio)
            else ratio_model.DrawingRatio.from_mapping(ratio)
        )
        self._lengths = ratio_model.world_lengths(self._ratio, self._default.lengths)
        self._intervals = {
            axis: ((self._raw.shape[i] - 1) // 2,) * 2 for axis, i in _INDEX.items()
        }
        self._display_params = getattr(source, "display_params", None) or {}
        coords = getattr(source, "coords", None) or {}
        units = getattr(source, "coord_units", None) or {}
        self._coords = {}
        self._units = {}
        for axis, count in zip((*ratio_model.AXES, "T"), self._raw.shape):
            key = "delay" if axis == "T" and "T" not in coords else axis
            values = np.asarray(coords.get(key, ()), dtype=float).reshape(-1)
            self._coords[axis] = values if values.size == count else np.arange(count)
            self._units[axis] = units.get(key) or ""

        name = getattr(source, "source_name", "")
        self.setWindowTitle(f"绘制比例 · {name}" if name else "绘制比例")
        self.setWindowIcon(vector_icons.drawing_ratio_icon())
        self.setWindowFlags(
            (self.windowFlags() & ~Qt.WindowContextHelpButtonHint) | Qt.WindowMaximizeButtonHint
        )
        self.setModal(False)
        self.setMinimumSize(540, 440)
        screen = self.screen().availableGeometry()
        self.resize(min(1060, int(screen.width() * 0.88)), min(790, int(screen.height() * 0.88)))

        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 9)
        root.setSpacing(8)
        grid = QGridLayout()
        grid.setSpacing(8)
        for index in range(2):
            grid.setColumnStretch(index, 1)
            grid.setRowStretch(index, 1)
        root.addLayout(grid, 1)

        self.preview = BoxPreview(self)
        self.preview.setAccessibleName("三维体预览")
        self.slice_views = {}
        for key, (horizontal, vertical, _) in _PLANES.items():
            view = SliceView(horizontal, vertical, self)
            view.set_reference_lengths(*self._pair(view, self._default.lengths))
            view.stretchRequested.connect(
                lambda width, height, v=view: self._on_stretch(v, width, height)
            )
            self.slice_views[key] = view

        self._cells = {}
        self._views = {"3D": self.preview, **self.slice_views}
        self._view_keys = {}
        for index, key in enumerate(("3D", "XY", "YZ", "XZ")):
            view = self._views[key]
            cell = QFrame(self)
            cell.setObjectName("ratioCell")
            cell.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Ignored)
            box = QVBoxLayout(cell)
            box.addWidget(view)
            grid.addWidget(cell, index // 2, index % 2)
            self._cells[key] = cell
            self._view_keys[view] = self._view_keys[cell] = key
            view.setFocusPolicy(Qt.StrongFocus)
            view.installEventFilter(self)
            cell.installEventFilter(self)

        self._active_key = self._slice_key = "XY"
        bar = QHBoxLayout()
        bar.setContentsMargins(4, 0, 2, 0)
        bar.setSpacing(8)
        tracks = QGridLayout()
        tracks.setSpacing(4)
        tracks.setColumnStretch(1, 1)
        bar.addLayout(tracks, 1)
        root.addLayout(bar)
        self.slice_icon, self.slice_slider = self._add_slider(tracks, 0)
        self._bind_slice()
        self.slice_slider.intervalChanged.connect(self._on_interval)

        self.scan_slider = None
        has_scan = getattr(source, "has_scan", None)
        if has_scan is None:
            has_scan = getattr(source, "has_scan_axis", True)
        if self._raw.ndim == 4 and has_scan:
            self.scan_icon, self.scan_slider = self._add_slider(tracks, 1)
            self.scan_slider.bind(
                "T", self._coords["T"], self._units["T"],
                getattr(source, "scan_interval", None) or (0, 0),
            )

        # 连续拖动仅消费最新的扫描范围，避免为每个鼠标事件重复投影整份四维数据。
        self._scan_timer = QTimer(self)
        self._scan_timer.setSingleShot(True)
        self._scan_timer.setInterval(36)
        self._scan_timer.timeout.connect(self._refresh_volume)
        if self.scan_slider is not None:
            self.scan_slider.intervalChanged.connect(self._on_scan_changed)
            self.scan_slider.interactionFinished.connect(self._flush_scan)

        self.reset_button = self._add_button(bar, "恢复默认绘制比例", self._reset_to_default)
        self.accept_button = self._add_button(bar, "确认绘制比例", self.accept)
        self._update_geometry()
        self._refresh_volume()
        self.apply_theme()
        self._views[self._active_key].setFocus()
        theme.changed.connect(self.apply_theme)

    @staticmethod
    def _pair(view, lengths):
        return lengths[_INDEX[view.horizontal]], lengths[_INDEX[view.vertical]]

    def _add_slider(self, layout, row):
        icon = QLabel(self)
        icon.setFixedSize(30, 30)
        icon.setAlignment(Qt.AlignCenter)
        slider = PreviewSlider(self)
        layout.addWidget(icon, row, 0, Qt.AlignCenter)
        layout.addWidget(slider, row, 1)
        return icon, slider

    def _add_button(self, layout, description, callback):
        button = QToolButton(self)
        button.setToolTip(description)
        button.setAccessibleName(description)
        button.setCursor(Qt.PointingHandCursor)
        button.setFixedSize(40, 36)
        button.setIconSize(QSize(21, 21))
        button.clicked.connect(callback)
        layout.addWidget(button, 0, Qt.AlignVCenter)
        return button

    def apply_theme(self, *_args):
        self.setStyleSheet(f"QDialog {{ background: {theme.BG_0}; }}")
        self.reset_button.setIcon(vector_icons.reset_arc_icon())
        self.reset_button.setStyleSheet(theme.tool_button_qss("quiet"))
        self.accept_button.setIcon(vector_icons.check_icon(theme.BG_3))
        self.accept_button.setStyleSheet(
            f"QToolButton {{ border: none; border-radius: 7px; background: {focus_color()}; }}"
            f"QToolButton:hover {{ background: {theme.ACCENT_HOVER}; }}"
            f"QToolButton:pressed {{ background: {theme.TEXT_2}; }}"
        )
        self._style_cells()
        self._set_icon(self.slice_icon, self.slice_slider)
        if self.scan_slider is not None:
            self._set_icon(self.scan_icon, self.scan_slider)
        for view in self._views.values():
            view.apply_theme()

    @staticmethod
    def _set_icon(icon, slider):
        icon.setPixmap(interval_icon(slider.axis_key).pixmap(26, 26))
        icon.setToolTip(slider.accessibleName())
        slider.update()

    def _style_cells(self):
        for key, cell in self._cells.items():
            active = key == self._active_key
            color = focus_color() if active else theme.BORDER_HEX
            width = FOCUS_RING_WIDTH if active else 1
            # Qt 将边框计入内容边距，切换焦点后仍需保持四张图的绘制矩形不变。
            inset = 5 - width
            cell.layout().setContentsMargins(inset, inset, inset, inset)
            cell.setStyleSheet(
                f"QFrame#ratioCell {{ background: {theme.CANVAS_BG};"
                f" border: {width}px solid {color}; border-radius: {FOCUS_RING_RADIUS}px; }}"
            )
            if key in self.slice_views:
                self.slice_views[key].set_active(active)

    def eventFilter(self, watched, event):
        if event.type() == QEvent.MouseButtonPress and event.button() == Qt.LeftButton:
            key = self._view_keys[watched]
            was_active = key == self._active_key
            self._focus_view(key)
            # 不响应按下前还不可见的手柄，首次点击切片只切换焦点。
            if not was_active and key in self.slice_views:
                self.slice_views[key].setFocus(Qt.MouseFocusReason)
                return True
        elif (event.type() == QEvent.FocusIn
              and event.reason() in (Qt.TabFocusReason, Qt.BacktabFocusReason)):
            self._focus_view(self._view_keys[watched])
        return super().eventFilter(watched, event)

    def _focus_view(self, key):
        if key == self._active_key:
            return
        self._active_key = key
        if key != "3D" and key != self._slice_key:
            self._slice_key = key
            self._bind_slice()
            self._refresh_preview()
        self._style_cells()

    def _bind_slice(self):
        axis = _PLANES[self._slice_key][2]
        self.slice_slider.bind(axis, self._coords[axis], self._units[axis], self._intervals[axis])
        self._set_icon(self.slice_icon, self.slice_slider)

    def ratio(self):
        return self._ratio

    def _on_stretch(self, view, width, height):
        updated = self._ratio
        for axis, length in ((view.horizontal, width), (view.vertical, height)):
            if length == self._lengths[_INDEX[axis]]:
                continue
            base = self._default.lengths[_INDEX[axis]]
            value = max(ratio_model.RATIO_MIN, min(length / base, ratio_model.RATIO_MAX))
            updated = updated.with_axis(axis, ratio_model.snapped_ratio(value))
        self._set_ratio(updated)

    def _reset_to_default(self):
        self._set_ratio(ratio_model.DrawingRatio())

    def _set_ratio(self, updated):
        if updated != self._ratio:
            self._ratio = updated
            self._lengths = ratio_model.world_lengths(updated, self._default.lengths)
            self._update_geometry()
            self._refresh_preview()

    def _update_geometry(self):
        for view in self.slice_views.values():
            view.set_lengths(*self._pair(view, self._lengths))
            view.set_default_ratio(self._ratio.is_default())

    def _on_interval(self, low, high):
        axis = _PLANES[self._slice_key][2]
        self._intervals[axis] = (low, high)
        self._refresh_slice(self._slice_key)
        self._refresh_preview()

    def _on_scan_changed(self, _low, _high):
        if self.scan_slider.is_dragging():
            if not self._scan_timer.isActive():
                self._scan_timer.start()
        else:
            self._refresh_volume()

    def _flush_scan(self):
        if self._scan_timer.isActive():
            self._scan_timer.stop()
            self._refresh_volume()

    def _refresh_volume(self):
        if self._raw.ndim == 3:
            volume = self._raw
        else:
            low, high = self.scan_slider.selected_indices() if self.scan_slider else (0, 0)
            volume = (
                self._raw[..., low] if low == high
                else self._raw[..., low:high + 1].sum(axis=3, dtype=np.float32)
            )
        self._volume = np.ascontiguousarray(volume, dtype=np.float32)
        self.set_display_style(self._display_params)

    def set_display_style(self, params):
        """只替换色彩映射。窗口内正在编辑的视角、取样范围和比例均独立保留。"""
        self._display_params = params
        self._display = RatioDisplay(self._volume, params)
        self._preview_volume = self._volume[..., ::-1] if self._display.flip_e else self._volume
        for key in self.slice_views:
            self._refresh_slice(key)
        self._refresh_preview()

    def _slice_image(self, key):
        axis = _PLANES[key][2]
        low, high = self._intervals[axis]
        index = _INDEX[axis]
        slices = [slice(None)] * 3
        slices[index] = slice(low, high + 1)
        return self._volume[tuple(slices)].mean(axis=index)

    def _refresh_slice(self, key):
        view = self.slice_views[key]
        axes = _PLANES[key][:2]
        extent = tuple(float(self._coords[k][i]) for k in axes for i in (0, -1))
        units = tuple(self._units[k] for k in axes)
        image = self._slice_image(key)
        if self._display.flip_e and view.vertical == "E":
            image = image[:, ::-1]
            extent = (*extent[:2], extent[3], extent[2])
        view.set_image(self._display.rgba(image), extent, units, smoothing=self._display.smoothing)

    def _refresh_preview(self):
        planes = []
        for axis in ratio_model.AXES:
            span = self._raw.shape[_INDEX[axis]] - 1
            bounds = self._intervals[axis]
            if axis == "E" and self._display.flip_e:
                bounds = (span - bounds[1], span - bounds[0])
            planes.append(tuple(point / span if span else 0.5 for point in bounds))
        self.preview.set_scene(
            lengths=self._lengths, planes=tuple(planes), labels=ratio_model.AXES,
            volume=self._preview_volume, full_shape=self._raw.shape[:3], display=self._display,
            active_axis=_INDEX[_PLANES[self._slice_key][2]],
        )

    def done(self, result):
        self._scan_timer.stop()
        theme.changed.disconnect(self.apply_theme)
        super().done(result)

    def accept(self):
        self.ratioCommitted.emit(self._ratio)
        super().accept()
