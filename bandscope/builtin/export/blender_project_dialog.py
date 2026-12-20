# -*- coding: utf-8 -*-
"""独立 Blender 工程导出、回读和逐条目显示编辑对话框。"""
from __future__ import annotations

import datetime
from pathlib import Path
import sys
import threading
from typing import Mapping
import uuid

from PyQt5.QtCore import Qt, QThreadPool, QTimer, QUrl, pyqtSignal
from PyQt5.QtGui import QDesktopServices
from PyQt5.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QDialog, QDoubleSpinBox, QFileDialog,
    QFormLayout, QFrame, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QProgressBar,
    QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)

import bandscope.ui.theme as theme
from bandscope.builtin.export.blender_export import (
    blender_version, detect_blender, remember_blender_path,
)
from bandscope.builtin.export.blender_jobs import BlenderProjectUpdateJob
from bandscope.builtin.export.blender_panel import (
    BlenderExportPanel, _BlenderTask, context_settings, notify_context,
)
from bandscope.exporting.blender_project import (
    BlenderProjectError, load_blender_project, update_snapshot_display,
)
from bandscope.processing.display_transfer import channels, opacity_reference_distance
from bandscope.core.display_style import (
    has_opacity_points,
    is_independent,
    legacy_display_style,
    legacy_render_quality,
    new_display_style,
    new_render_quality,
    resolved_display_style,
    resolved_render_quality,
    sanitized_legacy_opacity,
)
from bandscope.rendering.color_mapping import COLORMAP_OPTIONS
from bandscope.ui.fluent_icon import FluentIconLabel
from bandscope.ui.opacity_curve_editor import OpacityCurveEditor


class BlenderProjectEditor(QWidget):
    busyChanged = pyqtSignal(bool)
    updateSucceeded = pyqtSignal(str)

    def __init__(self, ctx=None, parent=None):
        super().__init__(parent)
        self._ctx = ctx
        self.settings = context_settings(ctx)
        self.project = None
        self._snapshots = {}
        self._dirty_ids = set()
        self._loaded_entry_id = None
        self._loading = False
        self._task = None
        self._cancel_event = None
        self._plotter = None
        self._volume_session = None
        self._display_token = 0
        self._build_ui()
        self.refresh_detection()

    def _build_ui(self):
        layout = QVBoxLayout(self)
        self.source_label = QLabel("尚未打开 Blender 工程")
        self.source_label.setWordWrap(True)
        layout.addWidget(self.source_label)
        self.warning_label = QLabel(
            "这里恢复的是 BandScope 导出的冻结 3D 结果，不是原始实验数据或完整处理链。"
            "宿主使用 PyVista/VTK；Cycles 与 VTK 的体积分不同，不承诺逐像素一致。"
        )
        self.warning_label.setWordWrap(True)
        self.warning_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        layout.addWidget(self.warning_label)

        body = QHBoxLayout()
        controls = QVBoxLayout()
        self.entry_combo = QComboBox()
        self.entry_combo.currentIndexChanged.connect(self._on_entry_changed)
        controls.addWidget(QLabel("工程条目（逐条目独立编辑）"))
        controls.addWidget(self.entry_combo)
        form = QFormLayout()
        self.cmap_combo = QComboBox()
        self.cmap_combo.addItems(COLORMAP_OPTIONS)
        form.addRow("Colormap", self.cmap_combo)
        self.level_spins = []
        for name, value in (("黑点", 0.0), ("Gamma", 50.0), ("白点", 100.0)):
            spin = QDoubleSpinBox()
            spin.setRange(0.0, 100.0)
            spin.setDecimals(2)
            spin.setValue(value)
            self.level_spins.append(spin)
            form.addRow(name, spin)
        self.include_zero = QCheckBox("显示域包含零")
        form.addRow("色阶范围", self.include_zero)
        self.lock_check = QCheckBox("使用工程自身锁定范围")
        self.lock_check.toggled.connect(self._on_lock_toggled)
        form.addRow("锁定色阶", self.lock_check)
        self.lock_low = QDoubleSpinBox()
        self.lock_high = QDoubleSpinBox()
        for spin in (self.lock_low, self.lock_high):
            spin.setRange(-1.0e12, 1.0e12)
            spin.setDecimals(6)
            spin.setEnabled(False)
        form.addRow("锁定下限", self.lock_low)
        form.addRow("锁定上限", self.lock_high)
        self.opacity_combo = QComboBox()
        for text, value in (("线性", "linear"), ("对数", "log"), ("幂函数", "power"), ("Sigmoid", "sigmoid")):
            self.opacity_combo.addItem(text, value)
        self.opacity_label = QLabel("不透明度映射")
        form.addRow(self.opacity_label, self.opacity_combo)
        self.display_mode_label = QLabel("兼容映射")
        form.addRow("显示模式", self.display_mode_label)
        self.volume_mode_label = QLabel("自发光（emission）")
        self.volume_mode_label.setWordWrap(True)
        form.addRow("导出时的数据体外观", self.volume_mode_label)
        self.independent_rows = []
        self.quality_rows = []

        def add_independent_row(text, widget, *, quality=False):
            label = QLabel(text)
            form.addRow(label, widget)
            self.independent_rows.append((label, widget))
            if quality:
                self.quality_rows.append((label, widget))

        self.opacity_spins = {}
        self.opacity_spin_rows = []
        for name, text, minimum, maximum, decimals, value in (
            ("threshold", "阈值（%）", 0.0, 100.0, 3, 0.0),
            ("transition", "起始过渡宽度（%）", 0.0, 100.0, 1, 0.0),
            ("gamma", "透明度 Gamma", 0.1, 4.0, 2, 1.4),
            ("density", "整体密度", 0.0, 100.0, 1, 12.0),
        ):
            spin = QDoubleSpinBox()
            spin.setRange(minimum, maximum)
            spin.setDecimals(decimals)
            spin.setValue(value)
            self.opacity_spins[name] = spin
            label = QLabel(text)
            form.addRow(label, spin)
            self.independent_rows.append((label, spin))
            self.opacity_spin_rows.append((label, spin))
        self.opacity_curve = OpacityCurveEditor(self)
        self.opacity_curve_label = QLabel("不透明度曲线")
        form.addRow(self.opacity_curve_label, self.opacity_curve)
        self.independent_rows.append((self.opacity_curve_label, self.opacity_curve))
        self.interpolation_combo = QComboBox()
        self.interpolation_combo.addItem("线性", "linear")
        self.interpolation_combo.addItem("最近邻", "nearest")
        add_independent_row("体插值", self.interpolation_combo, quality=True)
        self.resting_combo = QComboBox()
        self.resting_combo.addItem("标准", "standard")
        self.resting_combo.addItem("精细", "fine")
        add_independent_row("静止质量", self.resting_combo, quality=True)
        controls.addLayout(form)
        controls.addStretch(1)
        body.addLayout(controls, 1)

        self.preview_host = QWidget()
        self.preview_host.setMinimumSize(520, 390)
        preview_layout = QVBoxLayout(self.preview_host)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        self.preview_label = QLabel("打开工程后在这里显示宿主 VTK 冻结体预览")
        self.preview_label.setAlignment(Qt.AlignCenter)
        preview_layout.addWidget(self.preview_label)
        body.addWidget(self.preview_host, 2)
        layout.addLayout(body, 1)

        path_row = QHBoxLayout()
        path_row.addWidget(QLabel("Blender 路径"))
        self.path_edit = QLineEdit()
        path_row.addWidget(self.path_edit, 1)
        self.browse_button = QPushButton("选择…")
        self.browse_button.clicked.connect(self._browse_blender)
        path_row.addWidget(self.browse_button)
        layout.addLayout(path_row)
        theme.style_push_button(self.browse_button, "secondary")

        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        layout.addWidget(self.progress_bar)
        self.status_label = QLabel("打开已有工程后，可调整显示参数并原位置更新资产。")
        self.status_label.setWordWrap(True)
        layout.addWidget(self.status_label)
        actions = QHBoxLayout()
        self.update_button = QPushButton("更新工程")
        self.update_button.clicked.connect(self.start_update)
        self.update_button.setEnabled(False)
        theme.style_push_button(self.update_button, "primary")
        actions.addWidget(self.update_button)
        self.cancel_button = QPushButton("取消更新")
        self.cancel_button.clicked.connect(self.cancel)
        self.cancel_button.setEnabled(False)
        theme.style_push_button(self.cancel_button, "secondary")
        actions.addWidget(self.cancel_button)
        self.open_project_button = QPushButton("打开工程")
        self.open_project_button.clicked.connect(self.open_project)
        self.open_folder_button = QPushButton("打开文件夹")
        self.open_folder_button.clicked.connect(self.open_folder)
        for button in (self.open_project_button, self.open_folder_button):
            theme.style_push_button(button, "secondary")
            actions.addWidget(button)
        actions.addStretch(1)
        layout.addLayout(actions)

        self._preview_timer = QTimer(self)
        self._preview_timer.setSingleShot(True)
        self._preview_timer.setInterval(180)
        self._preview_timer.timeout.connect(self._refresh_preview)
        for widget in (self.cmap_combo, self.include_zero, self.opacity_combo, *self.level_spins,
                       self.lock_check, self.lock_low, self.lock_high,
                       *self.opacity_spins.values(),
                       self.interpolation_combo, self.resting_combo):
            if isinstance(widget, QComboBox):
                widget.currentIndexChanged.connect(self._on_display_changed)
            elif isinstance(widget, QCheckBox):
                widget.toggled.connect(self._on_display_changed)
            else:
                widget.valueChanged.connect(self._on_display_changed)
        self.opacity_curve.valueChanged.connect(self._on_display_changed)

    @property
    def busy(self):
        return self._task is not None

    @property
    def current_entry_id(self):
        value = self.entry_combo.currentData()
        return str(value) if value else None

    @property
    def current_snapshot(self):
        return self._snapshots.get(self.current_entry_id)

    def refresh_detection(self):
        path = detect_blender(self.settings, self.path_edit.text().strip())
        if path is not None:
            self.path_edit.setText(str(path))
            remember_blender_path(self.settings, path)

    def _browse_blender(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "选择 Blender 可执行文件", self.path_edit.text() or str(Path.home()),
            "Blender (blender.exe);;所有文件 (*)",
        )
        if path:
            self.path_edit.setText(path)
            remember_blender_path(self.settings, path)

    def load_project(self, blend_path):
        loaded = load_blender_project(blend_path)
        self.project = loaded
        self._snapshots = {entry.entry_id: entry.snapshot for entry in loaded.entries}
        self._dirty_ids.clear()
        shading = loaded.volume_shading
        self.volume_mode_label.setText(
            f"{shading['label']}（{shading['mode']}）；切换模式需要重新导出"
        )
        self.source_label.setText(
            f"工程：{loaded.blend_path}\n权威配置：{loaded.assets_path / 'scene.json'}；"
            "原位更新不会改写 .blend。"
        )
        warnings = list(loaded.warnings)
        if warnings:
            self.warning_label.setText("\n".join(warnings))
        else:
            self.warning_label.setText(
                "冻结 3D 结果；不恢复原始数据、时间轴或完整处理链。"
                "宿主使用 VTK，Cycles 与 VTK 的体积分差异仍需保留。"
            )
        self.warning_label.setText(
            self.warning_label.text() + "\n宿主预览不模拟 Blender 材质与灯光；请在 Blender 中查看实际受光。"
        )
        self._loading = True
        try:
            self.entry_combo.clear()
            for entry in loaded.entries:
                self.entry_combo.addItem(
                    f"{entry.entry_id} · {entry.snapshot.source_page_title}", entry.entry_id,
                )
            self.entry_combo.setCurrentIndex(0)
            self._load_current_controls()
            self._loaded_entry_id = self.current_entry_id
        finally:
            self._loading = False
        self.status_label.setText("已打开冻结工程；修改后点击“更新工程”。Blender 中已打开的工程更新后需重载 VDB 或重开。")
        self._sync_update_button()
        self._refresh_preview()
        return loaded

    def _load_current_controls(self):
        snapshot = self.current_snapshot
        if snapshot is None:
            return
        previous = self._loading
        self._loading = True
        try:
            cmap = snapshot.cmap_name
            if not cmap:
                if self.cmap_combo.itemData(0) != "":
                    self.cmap_combo.insertItem(0, "请选择色带（旧工程未保存）", "")
                self.cmap_combo.setCurrentIndex(0)
            else:
                index = self.cmap_combo.findText(cmap)
                if index < 0:
                    self.cmap_combo.addItem(cmap)
                    index = self.cmap_combo.count() - 1
                self.cmap_combo.setCurrentIndex(index)
            for spin, value in zip(self.level_spins, snapshot.levels_params):
                spin.setValue(float(value))
            self.include_zero.setChecked(bool(snapshot.payload.get("include_zero")))
            locked = snapshot.locked_range
            self.lock_check.setChecked(locked is not None)
            info = snapshot.payload.get("level_info") or {}
            finite = snapshot.payload["volume"][__import__("numpy").isfinite(snapshot.payload["volume"])]
            fallback = (float(finite.min()), float(finite.max())) if finite.size else (0.0, 1.0)
            low, high = locked or (
                info.get("data_min", fallback[0]), info.get("data_max", fallback[1]),
            )
            self.lock_low.setValue(float(low))
            self.lock_high.setValue(float(high))
            index = self.opacity_combo.findData(snapshot.payload.get("opacity_mode", "linear"))
            self.opacity_combo.setCurrentIndex(max(0, index))
            style = (snapshot.payload.get("display") or {}).get("background_style")
            if style is None:
                style = legacy_display_style(snapshot.levels_params, snapshot.payload.get("opacity_mode", "linear"))
            points_supported = self._project_supports_points()
            from bandscope.core.drawing_ratio import legacy_full_spacing

            reference_shape = snapshot.payload.get("full_shape", snapshot.payload["volume"].shape)
            reference = opacity_reference_distance(
                reference_shape,
                snapshot.payload.get("spacing") or legacy_full_spacing(reference_shape),
            )
            style = resolved_display_style(
                style, reference_distance=reference, convert_opacity=points_supported,
            )
            independent = is_independent(style)
            legacy_values = sanitized_legacy_opacity(style.get("opacity"))
            for name, spin in self.opacity_spins.items():
                spin.setValue(float(legacy_values[name]))
            if has_opacity_points((style.get("opacity") or {})):
                self.opacity_curve.set_opacity(style["opacity"])
            quality = resolved_render_quality(snapshot.payload.get("render_quality"))
            index = self.interpolation_combo.findData(quality["interpolation"])
            self.interpolation_combo.setCurrentIndex(max(0, index))
            index = self.resting_combo.findData(quality["resting"])
            self.resting_combo.setCurrentIndex(max(0, index))
            self.display_mode_label.setText(
                f"独立透明度（schema {self.project.schema_version} · 控制点）" if independent and points_supported
                else "独立透明度（schema 10 · 四参数）" if independent
                else "兼容映射"
            )
            self._sync_display_mode_rows()
        finally:
            self._loading = previous

    def _project_supports_points(self):
        return bool(self.project and self.project.supports_opacity_points)

    def _project_supports_interpolation(self):
        return bool(self.project and self.project.supports_opacity_interpolation)

    def _sync_display_mode_rows(self):
        style = (self.current_snapshot.payload.get("display") or {}).get("background_style") if self.current_snapshot else None
        independent = bool(self.project and self.project.supports_display_styles and is_independent(style))
        points_supported = self._project_supports_points()
        for label, widget in self.opacity_spin_rows:
            label.setVisible(independent and not points_supported)
            widget.setVisible(independent and not points_supported)
        self.opacity_curve_label.setVisible(independent and points_supported)
        self.opacity_curve.setVisible(independent and points_supported)
        self.opacity_curve.interpolation_selector.setEnabled(self._project_supports_interpolation())
        for label, widget in self.independent_rows:
            if (label, widget) in self.opacity_spin_rows or widget is self.opacity_curve:
                continue
            label.setVisible(independent)
            widget.setVisible(independent)
        self.opacity_label.setVisible(not independent)
        self.opacity_combo.setVisible(not independent)

    def _on_entry_changed(self, *_args):
        if self._loading:
            return
        self._store_controls()
        self._load_current_controls()
        self._loaded_entry_id = self.current_entry_id
        self._sync_update_button()
        self._refresh_preview()

    def _on_lock_toggled(self, checked):
        self.lock_low.setEnabled(bool(checked))
        self.lock_high.setEnabled(bool(checked))

    def _display_values(self):
        locked = None
        if self.lock_check.isChecked():
            low, high = self.lock_low.value(), self.lock_high.value()
            if high <= low:
                raise BlenderProjectError("锁定上限必须大于下限。")
            locked = (low, high)
        cmap = self.cmap_combo.currentText()
        if self.cmap_combo.currentData() == "" and cmap.startswith("请选择色带"):
            cmap = ""
        levels = tuple(spin.value() for spin in self.level_spins)
        opacity_mode = str(self.opacity_combo.currentData())
        snapshot = self.current_snapshot
        current_style = (snapshot.payload.get("display") or {}).get("background_style") if snapshot else None
        colormap_range = (current_style or {}).get("colormap_range", (0.0, 1.0))
        if self.project and self.project.supports_display_styles and is_independent(current_style):
            if self.project.supports_opacity_points:
                style = new_display_style(
                    levels, opacity_mode, colormap_range, self.opacity_curve.points(),
                    opacity_interpolation=self.opacity_curve.interpolation(),
                    opacity_segments=self.opacity_curve.segments(),
                )
            else:
                style = new_display_style(levels, opacity_mode, colormap_range)
                style["opacity"] = sanitized_legacy_opacity(current_style.get("opacity"))
                for name, spin in self.opacity_spins.items():
                    style["opacity"][name] = float(spin.value())
            quality = new_render_quality()
            quality["interpolation"] = str(self.interpolation_combo.currentData())
            quality["resting"] = str(self.resting_combo.currentData())
        else:
            style = legacy_display_style(levels, opacity_mode, colormap_range)
            quality = (snapshot.payload.get("render_quality") if snapshot else None) or legacy_render_quality()
        self._sync_display_mode_rows()
        return {
            "cmap_name": str(cmap),
            "levels_params": levels,
            "locked_range": locked,
            "include_zero": self.include_zero.isChecked(),
            "opacity_mode": opacity_mode,
            "display_style": style,
            "render_quality": quality,
        }

    def _store_controls(self):
        snapshot = self._snapshots.get(self._loaded_entry_id)
        if snapshot is None:
            return False
        values = self._display_values()
        update_snapshot_display(snapshot, **values)
        return True

    def _on_display_changed(self, *_args):
        if self._loading or self._loaded_entry_id not in self._snapshots:
            return
        try:
            self._store_controls()
        except BlenderProjectError as exc:
            self.status_label.setText(str(exc))
            self._sync_update_button()
            return
        self._dirty_ids.add(self._loaded_entry_id)
        self.status_label.setText(f"条目 {self._loaded_entry_id} 的显示参数已修改，尚未写入工程。")
        self._sync_update_button()
        self._preview_timer.start()

    def _sync_update_button(self):
        valid = bool(self.project is not None and self._dirty_ids and not self.busy)
        if valid:
            try:
                self._store_controls()
            except BlenderProjectError:
                valid = False
        self.update_button.setEnabled(valid)
        self.update_button.setText(f"更新工程（{len(self._dirty_ids)} 条目）" if self._dirty_ids else "更新工程")

    def _ensure_preview(self):
        if self._plotter is not None:
            return True
        if __import__("os").environ.get("QT_QPA_PLATFORM", "").lower() == "offscreen":
            return False
        try:
            from pyvistaqt import QtInteractor
            from bandscope.rendering.render_core import VolumeRenderSession

            self._plotter = QtInteractor(self.preview_host)
            self.preview_host.layout().addWidget(self._plotter)
            self.preview_label.hide()
            self._volume_session = VolumeRenderSession(self._plotter)
            self._plotter.set_background(theme.CANVAS_BG)
            return True
        except Exception as exc:
            self.preview_label.setText(f"VTK 预览不可用：{exc}")
            self._plotter = None
            self._volume_session = None
            return False

    def _refresh_preview(self):
        snapshot = self.current_snapshot
        if snapshot is None or not snapshot.cmap_name or not self._ensure_preview():
            return
        try:
            import numpy as np
            from bandscope.exporting.publication_renderers import _apply_snapshot_camera

            volume = np.asarray(snapshot.payload["volume"], dtype=np.float32)
            info = snapshot.payload["level_info"]
            style = (snapshot.payload.get("display") or {}).get("background_style")
            independent = is_independent(style)
            from bandscope.core.drawing_ratio import legacy_full_spacing

            unit_distance = (opacity_reference_distance(
                snapshot.payload["full_shape"],
                snapshot.payload.get("spacing")
                or legacy_full_spacing(snapshot.payload["full_shape"]),
            ) if independent else None)
            color, alpha = channels(
                volume, info, snapshot.payload["opacity_mode"],
                style=style, unit_distance=unit_distance,
            )
            fields = {"background_level_info": info, "color": color, "alpha": alpha,
                      "independent": independent}
            if independent:
                fields["opacity_unit_distance"] = unit_distance
            self._display_token += 1
            self._volume_session.render(
                volume, snapshot.levels_params, snapshot.payload["opacity_mode"],
                clip_ranges=snapshot.payload.get("clip_render_bounds"),
                show_axes=False, core_coords=snapshot.coords, cmap=snapshot.cmap_name,
                data_bounds=snapshot.payload["data_bounds"],
                full_shape=snapshot.payload["full_shape"],
                include_zero=snapshot.payload.get("include_zero", False),
                opacity_multiplier=None,
                axis_titles=snapshot.payload.get("axis_titles"),
                display_fields=fields,
                display_token=self._display_token,
                quality_config=snapshot.payload.get("render_quality"),
            )
            _apply_snapshot_camera(self._plotter, snapshot.camera)
            self._plotter.render()
        except Exception as exc:
            self.preview_label.setText(f"VTK 预览失败：{exc}")
            self.preview_label.show()

    def _baked_warnings(self, updates):
        records = []
        for entry_id in updates:
            state = self._snapshots[entry_id].payload.get("blender_project") or {}
            baked = state.get("baked_effects") or ()
            if baked:
                records.append(f"{entry_id}: {', '.join(baked)}")
        return records

    def start_update(self):
        if self.busy or not self._dirty_ids:
            return False
        try:
            self._store_controls()
        except BlenderProjectError as exc:
            self.status_label.setText(str(exc))
            return False
        updates = {entry_id: self._snapshots[entry_id] for entry_id in sorted(self._dirty_ids)}
        warnings = self._baked_warnings(updates)
        if warnings:
            answer = QMessageBox.warning(
                self, "确认丢弃已烘焙效果",
                "以下条目含局部增强、插件透明度倍率或旧格式未知效果。基础显示重算会改变或丢弃这些效果，"
                "不能宣称无损还原：\n\n" + "\n".join(warnings) + "\n\n是否继续原位更新？",
                QMessageBox.Yes | QMessageBox.Cancel, QMessageBox.Cancel,
            )
            if answer != QMessageBox.Yes:
                return False
        blender = detect_blender(self.settings, self.path_edit.text().strip())
        if blender is None:
            self.status_label.setText("未检测到有效 Blender；无法只读核对工程并写出 VDB。")
            return False
        try:
            version = blender_version(blender)
        except Exception as exc:
            self.status_label.setText(f"Blender 检测失败：{exc}")
            return False
        remember_blender_path(self.settings, blender)
        log_root = Path.cwd() / ".local" / "logs"
        if getattr(sys, "_MEIPASS", None):
            from PyQt5.QtCore import QStandardPaths
            log_root = Path(QStandardPaths.writableLocation(QStandardPaths.AppLocalDataLocation)) / "logs"
        log_path = log_root / (
            f"blender-update-{datetime.datetime.now():%Y%m%d-%H%M%S}-{uuid.uuid4().hex[:8]}.log"
        )
        self._cancel_event = threading.Event()
        job = BlenderProjectUpdateJob(
            self.project, updates, blender, cancel_event=self._cancel_event, log_path=log_path,
        )
        task = _BlenderTask(job)
        task.signals.progress.connect(self._on_progress)
        task.signals.succeeded.connect(self._on_succeeded)
        task.signals.failed.connect(self._on_failed)
        self._task = task
        self.progress_bar.setValue(0)
        self.status_label.setText(f"已检测 Blender {version}；正在核对工程并暂存更新，当前数据源不会改变。")
        self._set_busy_widgets(True)
        self.busyChanged.emit(True)
        QThreadPool.globalInstance().start(task)
        return True

    def _set_busy_widgets(self, busy):
        for widget in (self.entry_combo, self.cmap_combo, self.include_zero, self.opacity_combo,
                       self.path_edit, self.browse_button, *self.level_spins, self.lock_check,
                       self.lock_low, self.lock_high,
                       *self.opacity_spins.values(),
                       self.interpolation_combo, self.resting_combo):
            widget.setEnabled(not busy)
        self.cancel_button.setEnabled(busy)
        self.update_button.setEnabled(not busy and bool(self._dirty_ids))

    def _on_progress(self, percent, stage):
        self.progress_bar.setValue(int(percent))
        self.status_label.setText(f"{stage}（{int(percent)}%）")

    def _on_succeeded(self, result):
        self._task = None
        self._cancel_event = None
        self._set_busy_widgets(False)
        self.load_project(result.blend_path)
        self.progress_bar.setValue(100)
        self.status_label.setText(
            "工程已原位更新；.blend 字节未改写。若已在 Blender 中打开，请重新载入 VDB 或重开工程。"
        )
        self.busyChanged.emit(False)
        self.updateSucceeded.emit(str(result.blend_path))

    def _on_failed(self, message, cancelled):
        self._task = None
        self._cancel_event = None
        self._set_busy_widgets(False)
        self.progress_bar.setValue(0)
        self.status_label.setText("已取消；旧工程保持不变。" if cancelled else f"更新失败，旧工程保持不变：{message}")
        self.busyChanged.emit(False)
        if not cancelled:
            notify_context(self._ctx, "error", f"Blender 工程更新失败：{message}")
        self._sync_update_button()

    def cancel(self):
        if self._cancel_event is not None and self.busy:
            self._cancel_event.set()
            self.cancel_button.setEnabled(False)
            self.status_label.setText("正在取消；提交前将保留旧工程…")

    def open_project(self):
        if self.project is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.project.blend_path)))

    def open_folder(self):
        if self.project is not None:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(self.project.blend_path.parent)))

    def close_preview(self):
        self._preview_timer.stop()
        if self._plotter is not None:
            try:
                self._plotter.close()
            except Exception:
                pass
            self._plotter = None
            self._volume_session = None

    def apply_theme(self):
        self.warning_label.setStyleSheet(f"color: {theme.TEXT_2}; font-size: 11px;")
        if self._plotter is not None:
            try:
                self._plotter.set_background(theme.CANVAS_BG)
                self._plotter.render()
            except Exception:
                pass


class BlenderProjectDialog(QDialog):
    def __init__(self, ctx=None, parent=None):
        super().__init__(parent)
        self._ctx = ctx
        self.setObjectName("blender_project_dialog")
        self.setWindowTitle("Blender 工程")
        screen = QApplication.primaryScreen()
        available = screen.availableGeometry() if screen is not None else None
        width = 1180 if available is None else min(1180, max(900, available.width() - 80))
        height = 920 if available is None else min(920, max(640, available.height() - 100))
        self.resize(width, height)
        self._close_after_task = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)
        header = QHBoxLayout()
        self.title_icon = FluentIconLabel(self, "ic_fluent_cube_regular", 18, theme.TEXT_2)
        self.title_icon.setFixedSize(32, 32)
        self.title_icon.setAlignment(Qt.AlignCenter)
        self.title_icon.setStyleSheet(
            f"background: {theme.BG_3}; border: 1px solid {theme.BORDER_HEX}; border-radius: 7px;"
        )
        header.addWidget(self.title_icon)
        title_column = QVBoxLayout()
        title_column.setSpacing(2)
        self.title_label = QLabel("Blender 工程导出")
        self.title_label.setStyleSheet("font-size: 14px; font-weight: 600;")
        title_column.addWidget(self.title_label)
        subtitle = QLabel("导出、回读与原位更新，保留后续创作内容", self)
        self.subtitle_label = subtitle
        subtitle.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 10px;")
        title_column.addWidget(subtitle)
        header.addLayout(title_column)
        header.addStretch(1)
        self.new_button = QPushButton("新建导出")
        self.new_button.clicked.connect(self.show_export)
        self.open_existing_button = QPushButton("打开已有工程")
        self.open_existing_button.clicked.connect(lambda: self.open_existing())
        for button in (self.new_button, self.open_existing_button):
            theme.style_push_button(button, "quiet")
            header.addWidget(button)
        layout.addLayout(header)
        self.stack = QStackedWidget()
        # 125% 缩放的 1080p 屏幕上，导出面板的完整高度会超过可用桌面高度；
        # 用滚动区承载面板，避免控件被压缩重叠，底部操作按钮仍固定可见。
        self.export_scroll = QScrollArea()
        self.export_scroll.setWidgetResizable(True)
        self.export_scroll.setFrameShape(QFrame.NoFrame)
        self.export_panel = BlenderExportPanel(ctx, self.export_scroll)
        self.export_scroll.setWidget(self.export_panel)
        self.editor = BlenderProjectEditor(ctx, self)
        self.stack.addWidget(self.export_scroll)
        self.stack.addWidget(self.editor)
        layout.addWidget(self.stack, 1)
        footer = QHBoxLayout()
        self.export_button = QPushButton("导出 Blender 工程")
        # clicked 会附带 checked(bool)；用无参 lambda 隔离，避免它被当作
        # output_path 传入导出方法（Path(False) 的 TypeError 会触发 qFatal 闪退）。
        self.export_button.clicked.connect(lambda: self.export_panel.start_export())
        theme.style_push_button(self.export_button, "primary")
        footer.addStretch(1)
        footer.addWidget(self.export_button)
        self.close_button = QPushButton("关闭")
        self.close_button.clicked.connect(self.reject)
        theme.style_push_button(self.close_button, "secondary")
        footer.addWidget(self.close_button)
        layout.addLayout(footer)
        self.export_panel.availabilityChanged.connect(self._sync_buttons)
        self.export_panel.busyChanged.connect(self._on_busy)
        self.editor.busyChanged.connect(self._on_busy)
        self.export_panel.exportSucceeded.connect(self._toast)
        self.editor.updateSucceeded.connect(self._toast)
        self.apply_theme()
        self._sync_buttons()

    def apply_theme(self):
        self.title_icon.setStyleSheet(
            f"background: {theme.BG_3}; border: 1px solid {theme.BORDER_HEX}; border-radius: 7px;"
        )
        self.subtitle_label.setStyleSheet(f"color: {theme.TEXT_3}; font-size: 10px;")
        if hasattr(self.export_panel, "apply_theme"):
            self.export_panel.apply_theme()
        if hasattr(self.editor, "apply_theme"):
            self.editor.apply_theme()

    @property
    def busy(self):
        return self.export_panel.busy or self.editor.busy

    def _sync_buttons(self):
        exporting = self.stack.currentWidget() is self.export_scroll
        self.export_button.setVisible(exporting)
        self.export_button.setEnabled(exporting and self.export_panel.can_export)
        self.new_button.setEnabled(not self.busy)
        self.open_existing_button.setEnabled(not self.busy)

    def _on_busy(self, _busy):
        self._sync_buttons()
        if not self.busy and self._close_after_task:
            QTimer.singleShot(0, self.reject)

    def _toast(self, path):
        notify_context(self._ctx, "info", f"Blender 工程已写入：{path}")

    def show_export(self):
        if self.busy:
            return
        self.stack.setCurrentWidget(self.export_scroll)
        self.title_label.setText("Blender 工程导出")
        self.export_panel.refresh_pages()
        self.export_panel.refresh_index_groups(preserve_selection=True, reload_store=True)
        self.export_panel.progress_bar.setValue(0)
        self._sync_buttons()
        self.show()
        self.raise_()
        self.activateWindow()

    def open_existing(self, blend_path=None):
        if self.busy:
            return False
        if blend_path is None:
            from bandscope.builtin.export.blender_index_dialog import BlenderProjectIndexDialog

            picker = BlenderProjectIndexDialog(
                store=self.export_panel.index_store, ctx=self._ctx, parent=self,
            )
            if picker.exec_() != QDialog.Accepted or not picker.selected_blend_path:
                self.export_panel.refresh_index_groups(preserve_selection=True, reload_store=True)
                return False
            blend_path = picker.selected_blend_path
            self.export_panel.refresh_index_groups(preserve_selection=True, reload_store=True)
        if not blend_path:
            return False
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            self.editor.load_project(blend_path)
        except Exception as exc:
            QMessageBox.warning(self, "无法打开 Blender 工程", str(exc))
            return False
        finally:
            QApplication.restoreOverrideCursor()
        self.stack.setCurrentWidget(self.editor)
        self.title_label.setText("Blender 工程回读与显示编辑")
        self._sync_buttons()
        self.show()
        self.raise_()
        self.activateWindow()
        return True

    def apply_recipe_result(self, result: Mapping) -> bool:
        """把 Blender 复现配置提交结果中的导出设置与条目选择回填到导出面板。"""
        if not isinstance(result, Mapping):
            return False
        settings = result.get("export_settings")
        selections = result.get("selections")
        self.export_panel.apply_recipe_settings(
            dict(settings or {}) if isinstance(settings, Mapping) else {},
            list(selections or ()),
        )
        self.show_export()
        return bool(result.get("ok", False))

    def reject(self):
        if self.busy:
            self._close_after_task = True
            self.export_panel.cancel()
            self.editor.cancel()
            return
        self._close_after_task = False
        self.editor.close_preview()
        super().reject()

    def closeEvent(self, event):
        if self.busy:
            self._close_after_task = True
            self.export_panel.cancel()
            self.editor.cancel()
            event.ignore()
            return
        self.editor.close_preview()
        super().closeEvent(event)


def load_recipe_by_format_dialog(ctx, path, *, parent=None, source_paths=None):
    """按文档格式分发载入复现配置；Blender 配置成功后回填并打开导出对话框。"""
    from . import blender as blender_support

    result = blender_support.load_recipe_by_format(ctx, str(path), source_paths=source_paths)
    dialog = None
    if result.get("ok") and result.get("format") == "bandscope.blender-recipe":
        dialog = BlenderProjectDialog(ctx, parent)
        dialog.apply_recipe_result(result)
    return result, dialog


__all__ = [
    "BlenderProjectDialog",
    "BlenderProjectEditor",
    "load_recipe_by_format_dialog",
]
