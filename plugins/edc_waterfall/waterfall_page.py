# -*- coding: utf-8 -*-
"""EDC 瀑布图自定义派生页型：``edc_waterfall:waterfall``。

* 页面参数自包含（k / energy / raw_curves / curves / 标题与来源），配方可无损序列化；
* 自定义页视图控制器负责绘图与「切换偏移」按钮：按钮通过
  ``workspace.update_page_params`` 写回页面参数，控制器 ``on_page_updated`` 重绘；
* 导出只走页型声明的 ``export_formats = ("npz", "json")``，未声明格式返回
  ``unsupported_format``（由 core.export 统一拒绝）。
"""
from __future__ import annotations

import copy
import datetime
import io
import json
import re
from typing import Any, Dict, Mapping, Optional

import numpy as np

from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import ExportPayload
from bandscope.contracts.services import CORE_WORKSPACE
from bandscope.ui.curve_zoom_view import CurveZoomController

from .edc import (
    OFFSET_STEP,
    WaterfallResult,
    params_to_result,
)

PAGE_KIND = "edc_waterfall:waterfall"
DISPLAY_NAME = "EDC 瀑布图"
PLUGIN_VERSION = "2.0.4"
PAGE_SCHEMA_VERSION = 1
EXPORT_FORMATS = ("npz", "json")
RESERVED_PREFIX = "__bandscope_"

UI_RECOMPUTE_BUTTON_OBJECT_NAME = "edc_waterfall_offset_button"
UI_PAGE_WIDGET_OBJECT_NAME = "edc_waterfall_page_widget"


def page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _clean_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    return {
        str(key): copy.deepcopy(value)
        for key, value in dict(payload or {}).items()
        if not str(key).startswith(RESERVED_PREFIX)
    }


def _safe_filename(title: Any, fallback: str = "waterfall") -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", str(title or "").strip())
    text = text.strip(" .")[:80]
    return text or fallback


def _json_ready(value: Any) -> Any:
    if isinstance(value, np.ndarray):
        return value.tolist()
    if isinstance(value, (np.floating,)):
        return float(value)
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, Mapping):
        return {str(k): _json_ready(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_ready(item) for item in value]
    return value


class _WaterfallViewController:
    """自定义交互页控制器：Matplotlib 曲线 + 页面参数更新按钮。"""

    def __init__(self, view_id: str, page: Any, parent_widget: Any, ctx: Any) -> None:
        self.view_id = str(view_id or "")
        self._page = page
        self._ctx = ctx
        self._workspace = None
        if ctx is not None:
            try:
                self._workspace = ctx.get_service(CORE_WORKSPACE, required=False)
            except Exception:
                self._workspace = None
        self.disposed = 0
        self._widget = None
        self._figure = None
        self._axes = None
        self._canvas = None
        self._title_label = None
        self._offset_button = None
        self._last_result = None
        self._curve_zoom = None
        self._curve_zoom_captured = False
        self._build_widget(parent_widget)
        self.render()

    def _build_widget(self, parent_widget: Any) -> None:
        from PyQt5.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget
        from matplotlib.figure import Figure

        from bandscope.ui.mpl_canvas import BandScopeFigureCanvas

        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        widget = QWidget(parent)
        widget.setProperty("i18nScope", "edc_waterfall")
        widget.setObjectName(UI_PAGE_WIDGET_OBJECT_NAME)
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(6)
        top = QHBoxLayout()
        top.setSpacing(8)
        title = QLabel(str(getattr(self._page, "title", "") or DISPLAY_NAME), widget)
        title.setProperty("i18nSkip", True)
        title.setObjectName("edc_waterfall_title_label")
        top.addWidget(title, 1)
        button = QPushButton("切换偏移", widget)
        button.setObjectName(UI_RECOMPUTE_BUTTON_OBJECT_NAME)
        button.setToolTip("在 1.2 与 1.8 之间切换曲线偏移步长，写入页面参数并刷新")
        button.clicked.connect(self._toggle_offset)
        top.addWidget(button)
        layout.addLayout(top)
        figure = Figure(figsize=(5.0, 3.6), dpi=100, constrained_layout=True)
        canvas = BandScopeFigureCanvas(figure)
        axes = figure.add_subplot(111)
        layout.addWidget(canvas, 1)
        self._widget = widget
        self._figure = figure
        self._canvas = canvas
        self._axes = axes
        self._title_label = title
        self._offset_button = button
        self._curve_zoom = CurveZoomController(canvas, axes)

    def widget(self) -> Any:
        return self._widget

    def _toggle_offset(self) -> None:
        if self.disposed:
            return
        page = self._page
        page_id = str(getattr(page, "page_id", "") or "")
        workspace = self._workspace
        if not page_id or workspace is None:
            return
        current = float(page_params(page).get("offset_step") or OFFSET_STEP)
        new_value = 1.8 if abs(current - OFFSET_STEP) < 1e-9 else float(OFFSET_STEP)
        try:
            workspace.update_page_params(page_id, {"offset_step": new_value}, recompute=True)
        except Exception:
            pass

    def render(self) -> None:
        if self.disposed or self._axes is None:
            return
        axes = self._axes
        axes.clear()
        params = page_params(self._page)
        stale_error = ""
        try:
            result = params_to_result(params)
            self._last_result = result
        except Exception:
            # 参数无效时保留上次成功结果，并在标题上明确标注（G6-080）。
            result = self._last_result
            if result is None:
                self._clear_curve_zoom()
                if self._canvas is not None:
                    self._canvas.draw_idle()
                return
            stale_error = "Invalid parameters. Showing the last valid result."
        try:
            from bandscope.ui import theme

            axes.set_facecolor(theme.CANVAS_BG)
            text_color = theme.TEXT_1
            grid_color = theme.BORDER_HEX
            accent_color = getattr(theme, "ACCENT", theme.TEXT_1)
        except Exception:
            axes.set_facecolor("#1b1d21")
            text_color = "#e6e6e6"
            grid_color = "#3a3d42"
            accent_color = "#e7e9ec"
        energy = np.asarray(result.energy, dtype=np.float64).reshape(-1)
        curves = np.asarray(result.curves, dtype=np.float64)
        if energy.size > 1 and float(energy[0]) > float(energy[-1]):
            # 能量轴降序时翻转轴与曲线，按物理升序绘制。
            energy = np.flip(energy, axis=0)
            curves = np.flip(curves, axis=1)
        k_values = np.asarray(result.k, dtype=np.float64).reshape(-1)
        offset_step = float(result.offset_step or OFFSET_STEP)
        if result.curve_offsets is not None:
            offsets = np.asarray(result.curve_offsets, dtype=np.float64).reshape(-1)
        else:
            offsets = np.arange(curves.shape[0], dtype=np.float64) * offset_step
        if offsets.size != curves.shape[0]:
            offsets = np.arange(curves.shape[0], dtype=np.float64) * offset_step
        x_transform = axes.get_xaxis_transform()
        series = []
        for index in range(curves.shape[0]):
            curve = curves[index]
            if not np.any(np.isfinite(curve)):
                continue
            offset = float(offsets[index])
            axes.plot(curve + offset, energy, color=accent_color, linewidth=1.5)
            series.append((curve + offset, energy))
            if index < k_values.size:
                axes.text(
                    offset + 0.5,
                    1.03,
                    f"{float(k_values[index]):.2f}",
                    color=text_color,
                    fontsize=8,
                    ha="center",
                    va="bottom",
                    transform=x_transform,
                    clip_on=False,
                )
        title = str(result.plot_title or result.title or "")
        if stale_error:
            title = f"{title}  ⚠ {stale_error}"
        axes.set_title(title, color=text_color, fontsize=10, pad=28)
        axes.set_xlabel(str(result.xlabel or ""), color=text_color)
        axes.set_ylabel(str(result.ylabel or ""), color=text_color)
        axes.tick_params(colors=text_color, labelsize=8)
        axes.grid(True, color=grid_color, linewidth=0.5, alpha=0.35)
        for spine in axes.spines.values():
            spine.set_color(grid_color)
        axes.set_xlim(-0.1, max(1.25, (curves.shape[0] - 1) * offset_step + 1.1))
        display_e_flip = params.get("display_e_flip")
        if display_e_flip is None:
            display_e_flip = params.get("e_flip")
        if isinstance(display_e_flip, str):
            display_e_flip = display_e_flip.strip().lower() in ("1", "true", "yes", "on")
        if bool(display_e_flip):
            # 瀑布图的 E 在纵轴：只反向显示方向，能量轴与采样保持原始排列。
            axes.invert_yaxis()
        self._capture_curve_zoom_baseline(series)
        if self._canvas is not None:
            self._canvas.draw_idle()

    def on_theme_changed(self, theme_name: str) -> None:
        axes = getattr(self, "_axes", None)
        figure = getattr(self, "_figure", None)
        canvas = getattr(self, "_canvas", None)
        if axes is None or figure is None:
            self.render()
            return
        try:
            from bandscope.ui import theme

            bg = theme.CANVAS_BG
            text_color = theme.TEXT_1
            grid_color = theme.BORDER_HEX
            accent_color = theme.ACCENT
        except Exception:
            self.render()
            return
        figure.set_facecolor(bg)
        axes.set_facecolor(bg)
        for line in axes.lines:
            line.set_color(accent_color)
        for artist in axes.texts:
            artist.set_color(text_color)
        axes.title.set_color(text_color)
        axes.xaxis.label.set_color(text_color)
        axes.yaxis.label.set_color(text_color)
        axes.tick_params(colors=text_color)
        axes.grid(True, color=grid_color, linewidth=0.5, alpha=0.35)
        for spine in axes.spines.values():
            spine.set_color(grid_color)
        if canvas is not None:
            sync_bg = getattr(canvas, "sync_background", None)
            if callable(sync_bg):
                sync_bg()
            canvas.draw_idle()

    def on_view_focus_changed(self, focused: bool) -> None:
        return None

    # ---- 曲线页缩放 / 平移 / 缩略图（可选能力；画布服务按 hasattr 探测） ----
    def _capture_curve_zoom_baseline(self, series: Any) -> None:
        """采集缩放基线（首次渲染复位，同页刷新保留倍率）。"""
        new_page = not self._curve_zoom_captured
        self._curve_zoom_captured = True
        try:
            self._curve_zoom.capture_baseline(new_page=new_page, series=series)
        except Exception:  # noqa: BLE001 - 缩放不可用不得影响曲线绘制
            pass

    def _clear_curve_zoom(self) -> None:
        self._curve_zoom_captured = False
        try:
            if self._curve_zoom is not None:
                self._curve_zoom.clear()
        except Exception:  # noqa: BLE001
            pass

    def curve_zoom_snapshot(self) -> Dict[str, Any]:
        zoom = self._curve_zoom
        return zoom.snapshot() if zoom is not None else {"available": False}

    def set_curve_zoom_ratio(self, ratio_x: Any, ratio_y: Any) -> bool:
        """写入横 / 纵轴放大倍率；本视图当前没有曲线时返回 False。"""
        zoom = self._curve_zoom
        if zoom is None or not zoom.available():
            return False
        zoom.set_ratio(ratio_x, ratio_y)
        return True

    def reset_curve_zoom(self) -> bool:
        """回到放大前的视图；本视图当前没有曲线时返回 False。"""
        zoom = self._curve_zoom
        if zoom is None or not zoom.available():
            return False
        zoom.reset()
        return True

    def set_curve_zoom_listener(self, listener: Any) -> None:
        zoom = self._curve_zoom
        if zoom is not None:
            zoom.set_listener(listener)

    def on_page_updated(self, page: Any) -> None:
        if page is not None:
            self._page = page
        try:
            if self._title_label is not None:
                self._title_label.setText(str(getattr(self._page, "title", "") or DISPLAY_NAME))
        except RuntimeError:
            pass
        self.render()

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1, "view_id": self.view_id}

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        return None

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed += 1
        try:
            if self._curve_zoom is not None:
                self._curve_zoom.dispose()
        except Exception:  # noqa: BLE001
            pass
        self._curve_zoom = None
        try:
            if self._figure is not None:
                self._figure.clear()
        except Exception:
            pass
        self._figure = None
        self._axes = None
        self._canvas = None
        self._title_label = None
        self._offset_button = None
        self._last_result = None
        widget = self._widget
        self._widget = None
        if widget is not None:
            try:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            except RuntimeError:
                pass
        self._ctx = None
        self._workspace = None


class WaterfallPageProvider:
    """``ext.page_types`` 贡献项：``edc_waterfall:waterfall``。"""

    page_kind = PAGE_KIND
    display_name = DISPLAY_NAME
    requires_source = False
    can_duplicate = True
    surface_kind = "custom_widget"
    export_formats = EXPORT_FORMATS
    owner_plugin_id = "edc_waterfall"
    plugin_version = PLUGIN_VERSION
    page_schema_version = PAGE_SCHEMA_VERSION

    def __init__(self) -> None:
        self.controllers: list = []

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {})) if isinstance(init_args, Mapping) else {}
        params.pop(RESERVED_PREFIX + "missing_plugin_envelope__", None)
        result = params_to_result(params)
        if result.curves.shape[0] < 1:
            raise ValueError("EDC 瀑布图至少需要一条曲线。")
        return params

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> WaterfallResult:
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        return params_to_result(page_params(page))

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        controller = _WaterfallViewController(view_id, page, parent_widget, ctx)
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return _clean_payload(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        params = _clean_payload(payload or {})
        params.setdefault("schema", 1)
        return params

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        fmt = str(format_id or "").strip().lower()
        if fmt not in self.export_formats:
            raise ContractError(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"{PAGE_KIND} 未声明导出格式：{format_id!r}",
            )
        params = _clean_payload(page_params(page))
        result = params_to_result(params)
        title = _safe_filename(getattr(page, "title", "") or result.title or DISPLAY_NAME)
        if fmt == "json":
            payload: Dict[str, Any] = {
                "page_kind": PAGE_KIND,
                "title": str(getattr(page, "title", "") or ""),
                "plot_title": result.plot_title,
                "k_label": result.k_label,
                "integrated_label": result.integrated_label,
                "ylabel": result.ylabel,
                "xlabel": result.xlabel,
                "offset_step": float(result.offset_step),
                "k": _json_ready(result.k),
                "sample_indices": _json_ready(result.sample_indices),
                "energy": _json_ready(result.energy),
                "raw_curves": _json_ready(result.raw_curves),
                "curves": _json_ready(result.curves),
                "params": _json_ready(result.params),
                "source": _json_ready(params.get("source") or {}),
                "exported_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            }
            text = json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
            return ExportPayload(
                format_id="json",
                suggested_filename=f"{title}.json",
                mime_type="application/json",
                text=text,
            )
        buffer = io.BytesIO()
        np.savez(
            buffer,
            k=np.asarray(result.k, dtype=np.float64),
            sample_indices=np.asarray(result.sample_indices, dtype=np.int64),
            energy=np.asarray(result.energy, dtype=np.float64),
            raw_curves=np.asarray(result.raw_curves, dtype=np.float64),
            curves=np.asarray(result.curves, dtype=np.float64),
            offset_step=np.asarray([float(result.offset_step)], dtype=np.float64),
            title=np.asarray([str(getattr(page, "title", "") or result.title or "")]),
            plot_title=np.asarray([str(result.plot_title or "")]),
            xlabel=np.asarray([str(result.xlabel or "")]),
            ylabel=np.asarray([str(result.ylabel or "")]),
            k_label=np.asarray([str(result.k_label or "")]),
            integrated_label=np.asarray([str(result.integrated_label or "")]),
        )
        return ExportPayload(
            format_id="npz",
            suggested_filename=f"{title}.npz",
            mime_type="application/octet-stream",
            data=buffer.getvalue(),
        )


__all__ = [
    "DISPLAY_NAME",
    "EXPORT_FORMATS",
    "PAGE_KIND",
    "PAGE_SCHEMA_VERSION",
    "PLUGIN_VERSION",
    "UI_RECOMPUTE_BUTTON_OBJECT_NAME",
    "WaterfallPageProvider",
    "page_params",
];
