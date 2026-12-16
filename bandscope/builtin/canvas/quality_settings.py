# -*- coding: utf-8 -*-
"""builtin.canvas 的「3D 渲染质量」设置页（迁自 1.x ui/settings_dialog.py）。

三个选项与 1.x 一致：质量模式（旧版 / 显式）、体插值（最近邻 / 线性）、
静止质量（标准 / 精细）。读取与写回都经 ``ctx.settings_store()`` 的
``render_3d_quality`` 键；写回后由画布服务把新配置应用到所有现有 3D 视图。
另有「显示 3D 坐标轴」开关（``show_3d_axes`` 键，默认开启，与 1.x 一致），
写回后由画布服务同步到所有 3D 渲染面。
"""
from __future__ import annotations

from typing import Any, Mapping, Optional

from PyQt5.QtCore import QSignalBlocker
from PyQt5.QtWidgets import QCheckBox, QComboBox, QFormLayout, QLabel, QVBoxLayout, QWidget

from bandscope.contracts.services import CORE_CANVAS
from bandscope.core.display_style import (
    legacy_render_quality,
    new_render_quality,
    resolved_render_quality,
)
from bandscope.ui import theme

SETTINGS_PAGE_ID = "builtin.canvas.render_quality"
RENDER_QUALITY_SETTING_KEY = "render_3d_quality"
SHOW_3D_AXES_SETTING_KEY = "show_3d_axes"
DEFAULT_SHOW_3D_AXES = True
UI_PAGE_OBJECT_NAME = "builtin_canvas_render_quality_page"
SHOW_3D_AXES_OBJECT_NAME = "builtin_canvas_show_3d_axes"

MODE_OPTIONS = (("显式采样", "explicit"), ("旧版兼容", "legacy"))
INTERPOLATION_OPTIONS = (("线性", "linear"), ("最近邻", "nearest"))
RESTING_OPTIONS = (
    ("标准（0.5 × 最小间距）", "standard"),
    ("精细（0.25 × 最小间距）", "fine"),
)


def normalise_stored_quality(raw: Any) -> Optional[dict]:
    """把设置存储里的原始值收敛为规范质量字典；缺省/无效返回 None。"""
    if not isinstance(raw, Mapping):
        return None
    if raw.get("mode") not in ("legacy", "explicit"):
        return None
    return resolved_render_quality(dict(raw))


def initial_quality_from_store(store: Any) -> Optional[dict]:
    """读取设置存储中的 3D 渲染质量；缺失或畸形保持缺省（None）。"""
    if store is None:
        return None
    try:
        raw = store.get(RENDER_QUALITY_SETTING_KEY)
    except Exception:
        return None
    return normalise_stored_quality(raw)


def normalise_show_3d_axes(raw: Any) -> bool:
    """把设置存储里的原始值收敛为布尔值；缺省或无效回退默认开启。"""
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)) and raw in (0, 1):
        return bool(raw)
    if isinstance(raw, str):
        text = raw.strip().lower()
        if text in ("1", "true", "on", "yes"):
            return True
        if text in ("0", "false", "off", "no"):
            return False
    return bool(DEFAULT_SHOW_3D_AXES)


def initial_show_axes_from_store(store: Any) -> bool:
    """读取设置存储中的 3D 坐标轴开关；缺失或畸形回退默认开启（与 1.x 一致）。"""
    if store is None:
        return bool(DEFAULT_SHOW_3D_AXES)
    try:
        raw = store.get(SHOW_3D_AXES_SETTING_KEY)
    except Exception:
        return bool(DEFAULT_SHOW_3D_AXES)
    return normalise_show_3d_axes(raw)


class RenderQualitySettingsPage(QWidget):
    """「3D 渲染质量」设置页：三个组合框写回 settings_store 并触发现有 3D 视图重绘。"""

    def __init__(
        self,
        parent: Optional[QWidget] = None,
        *,
        ctx: Any = None,
        settings_store: Any = None,
        canvas: Any = None,
    ) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._settings = settings_store
        if self._settings is None and ctx is not None:
            try:
                self._settings = ctx.settings_store()
            except Exception:
                self._settings = None
        self._canvas = canvas
        if self._canvas is None and ctx is not None:
            try:
                self._canvas = ctx.get_service(CORE_CANVAS, required=False)
            except Exception:
                self._canvas = None
        self._syncing = False
        self.setObjectName(UI_PAGE_OBJECT_NAME)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(12)

        heading = QLabel("3D 渲染质量", self)
        heading.setStyleSheet("font-size: 20px; font-weight: 600;")
        layout.addWidget(heading)
        hint = QLabel("应用于所有数据源的 3D 视图。", self)
        hint.setWordWrap(True)
        hint.setStyleSheet(f"color: {theme.TEXT_2};")
        layout.addWidget(hint)

        form = QFormLayout()
        form.setVerticalSpacing(12)
        self.mode = self._combo("builtin_canvas_render_quality_mode", MODE_OPTIONS)
        self.interpolation = self._combo(
            "builtin_canvas_render_quality_interpolation", INTERPOLATION_OPTIONS
        )
        self.resting = self._combo("builtin_canvas_render_quality_resting", RESTING_OPTIONS)
        self.show_axes = QCheckBox("显示 3D 坐标轴与刻度", self)
        self.show_axes.setObjectName(SHOW_3D_AXES_OBJECT_NAME)
        self.show_axes.setChecked(initial_show_axes_from_store(self._settings))
        form.addRow("质量模式", self.mode)
        form.addRow("体插值", self.interpolation)
        form.addRow("静止质量", self.resting)
        form.addRow("坐标轴", self.show_axes)
        layout.addLayout(form)
        layout.addStretch(1)

        stored = initial_quality_from_store(self._settings)
        self.set_quality_config(stored if stored is not None else legacy_render_quality())
        for combo in (self.mode, self.interpolation, self.resting):
            combo.currentIndexChanged.connect(self._on_edited)
        self.show_axes.toggled.connect(self._on_show_axes_toggled)

    def _combo(self, object_name: str, options) -> QComboBox:
        combo = QComboBox(self)
        combo.setObjectName(object_name)
        for label, value in options:
            combo.addItem(label, value)
        return combo

    # ------------------------------------------------------------------ 读写
    def quality_config(self) -> dict:
        """当前三组合框对应的规范质量配置。"""
        return resolved_render_quality(
            {
                "mode": self.mode.currentData(),
                "interpolation": self.interpolation.currentData(),
                "resting": self.resting.currentData(),
            }
        )

    def set_quality_config(self, quality: Any) -> None:
        """把质量配置回显到控件（不触发写回）；旧版模式下禁用插值/静止项。"""
        config = resolved_render_quality(quality)
        self._syncing = True
        try:
            for combo, key in (
                (self.mode, "mode"),
                (self.interpolation, "interpolation"),
                (self.resting, "resting"),
            ):
                blocker = QSignalBlocker(combo)
                try:
                    combo.setCurrentIndex(max(0, combo.findData(config[key])))
                finally:
                    del blocker
            explicit = config["mode"] == "explicit"
            self.interpolation.setEnabled(explicit)
            self.resting.setEnabled(explicit)
        finally:
            self._syncing = False

    def _on_edited(self, *_args: Any) -> None:
        if self._syncing:
            return
        config = self.quality_config()
        self.set_quality_config(config)
        if self._settings is not None:
            try:
                self._settings.set(RENDER_QUALITY_SETTING_KEY, dict(config))
            except Exception:
                pass
        if self._canvas is not None:
            setter = getattr(self._canvas, "set_render_quality_config", None)
            if callable(setter):
                try:
                    setter(dict(config))
                except Exception:
                    pass

    def show_axes_enabled(self) -> bool:
        return bool(self.show_axes.isChecked())

    def set_show_axes(self, enabled: Any) -> None:
        """回显 3D 坐标轴开关（不触发写回）。"""
        value = normalise_show_3d_axes(enabled)
        blocker = QSignalBlocker(self.show_axes)
        try:
            self.show_axes.setChecked(value)
        finally:
            del blocker

    def _on_show_axes_toggled(self, checked: bool) -> None:
        value = bool(checked)
        if self._settings is not None:
            try:
                self._settings.set(SHOW_3D_AXES_SETTING_KEY, value)
            except Exception:
                pass
        if self._canvas is not None:
            setter = getattr(self._canvas, "set_show_3d_axes", None)
            if callable(setter):
                try:
                    setter(value)
                except Exception:
                    pass


def create_render_quality_settings_page(parent: Any, ctx: Any) -> QWidget:
    """``ext.settings_pages`` 模块级工厂（无闭包）。"""
    return RenderQualitySettingsPage(parent, ctx=ctx)


__all__ = [
    "DEFAULT_SHOW_3D_AXES",
    "INTERPOLATION_OPTIONS",
    "MODE_OPTIONS",
    "RENDER_QUALITY_SETTING_KEY",
    "RESTING_OPTIONS",
    "RenderQualitySettingsPage",
    "SETTINGS_PAGE_ID",
    "SHOW_3D_AXES_OBJECT_NAME",
    "SHOW_3D_AXES_SETTING_KEY",
    "UI_PAGE_OBJECT_NAME",
    "create_render_quality_settings_page",
    "initial_quality_from_store",
    "initial_show_axes_from_store",
    "normalise_show_3d_axes",
    "normalise_stored_quality",
];
