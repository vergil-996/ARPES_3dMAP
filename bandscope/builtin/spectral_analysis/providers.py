# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 页型提供者（PageTypeProvider 实现）与视图控制器。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.canvas import (
    CurveOverlay2D,
    EventAction,
    Handle2D,
    ImageOverlay2D,
    Line2D,
    Point2D,
    Polygon2D,
    Polyline2D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.data import DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import ExportPayload
from bandscope.contracts.services import CORE_DATA
from bandscope.core.axis_interval import AxisInterval, nearest_index
from bandscope.core.interval_binding import (
    INTERVAL_KIND_AXIS,
    INTERVAL_KIND_TIME,
    IntervalBinding,
)
from bandscope.core.result_1d import curve_mirror_offset

from bandscope.ui.curve_zoom_view import CurveZoomController

from . import common, contexts, exporting, intervals, recompute
from .common import (
    PAGE_KIND_CURVE_COMPARISON,
    PAGE_KIND_EDC,
    PAGE_KIND_ENERGY_DOS,
    PAGE_KIND_GENERIC_CURVES,
    PAGE_KIND_GENERIC_CURVE,
    PAGE_KIND_GENERIC_MAP2D,
    PAGE_KIND_LOG_CURVE,
    PAGE_KIND_SECOND_DERIVATIVE,
    PAGE_KIND_SLICE_DOS,
    SUPPORTED_FORMATS_1D,
    SUPPORTED_FORMATS_2D,
    axis_label_text,
    canonical_kind,
    normalize_curve_snapshot,
    SPATIAL_KEYS,
    normalize_curves,
    normalize_map,
    page_params,
    snapshot_axes_by_role,
)
from .render_support import build_display_metadata


class _CompanionController:
    """内置渲染面的轻量伴随控制器（只满足 PageViewController 协议）。"""

    def __init__(self, view_id: str, page: Any) -> None:
        self.view_id = str(view_id or "")
        self.page = page
        self._state: Dict[str, Any] = {"schema_version": 1}
        self.disposed = 0

    def widget(self) -> Any:
        return None

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return copy.deepcopy(self._state)

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        if isinstance(state, Mapping):
            self._state = copy.deepcopy(dict(state))

    def on_page_updated(self, page: Any) -> None:
        if page is not None:
            self.page = page

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed += 1
        self.page = None


class _TimeIntervalBindableMixin:
    """可选 interval_binding 协议：子类声明是否支持时间区间绑定与可重算判定。"""

    supports_time_binding = False

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        return False

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return None

    def interval_binding(self, page: Any, axes: Any, *, kind: str) -> Optional[IntervalBinding]:
        if kind != INTERVAL_KIND_TIME or not self.supports_time_binding:
            return None
        space = intervals.time_space_from_axes(axes)
        if space is None:
            return None
        params = page_params(page)
        interval = intervals.read_time_interval(
            params,
            space,
            fallback_params=self._time_binding_fallback_params(page, params),
        )
        editable = bool(self._time_binding_editable(page, params))
        return intervals.make_time_binding(kind, space, interval, editable=editable)


def _edc_fallback_params(page: Any, params: Mapping[str, Any]) -> Any:
    source = params.get("edc_source")
    return source.get("params") if isinstance(source, Mapping) else None


def _source_fallback_params(page: Any, params: Mapping[str, Any]) -> Any:
    source = params.get("source_params")
    return source if isinstance(source, Mapping) else None


class _OneDimensionalPageProvider(_TimeIntervalBindableMixin):
    """1D 曲线结果页公共实现。"""

    page_kind = ""
    display_name = "1D 曲线结果"
    requires_source = True
    can_duplicate = True
    surface_kind = "1d"
    export_formats = SUPPORTED_FORMATS_1D
    _ctx: Any = None

    def _denoised_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        context = self._build_context(page, data, cancel)
        return recompute.apply_curve_denoise(self._ctx, page, context)

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {})) if isinstance(init_args, Mapping) else {}
        self._validate_params(params)
        return params

    def _validate_params(self, params: Mapping[str, Any]) -> None:
        return None

    def _build_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        raise NotImplementedError

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        context = self._denoised_context(page, data, cancel)
        if context.get("view") != "1d":
            raise ValueError("1D 页面提供者只接受单曲线上下文。")
        params = page_params(page)
        x_axis_key = str(context.get("x_axis_key") or "")
        flip = bool(params.get("e_flipped", False)) and x_axis_key == "E"
        metadata = build_display_metadata(params)
        metadata["x_axis_key"] = x_axis_key
        metadata["title"] = str(context.get("title") or getattr(page, "title", "") or "")
        if "page_denoise_applied_id" in context:
            metadata["page_denoise_applied_id"] = context["page_denoise_applied_id"]
        if "denoise_execution" in context:
            metadata["denoise_execution"] = copy.deepcopy(context["denoise_execution"])
        return common.build_curve_snapshot(
            context.get("x_data"),
            context.get("y_data"),
            x_role=x_axis_key or "X",
            x_label=str(context.get("xlabel") or ""),
            x_unit=str(context.get("x_unit") or ""),
            y_label=str(context.get("ylabel") or "Intensity (a.u.)"),
            y_unit=str(context.get("y_unit") or ""),
            source_id=str(getattr(page, "source_id", "") or ""),
            page_id=str(getattr(page, "page_id", "") or "") or None,
            metadata=metadata,
            e_flipped=flip,
            flip_x=flip,
        )

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        return _CompanionController(view_id, page)

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return copy.deepcopy(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {})) if isinstance(payload, Mapping) else {}

    def export_formats_for(self, page: Any) -> Tuple[str, ...]:
        try:
            context = self._build_context(page, None, None)
            model = exporting.build_1d_model(page, context, None)
            allow = bool(model.allow_tabular)
        except Exception:
            allow = True
        if allow:
            return tuple(self.export_formats)
        return tuple(fmt for fmt in self.export_formats if fmt not in ("csv", "txt"))

    def export_dialog_info(self, page: Any, data: Any = None) -> Dict[str, Any]:
        try:
            context = self._build_context(page, data, None)
            model = exporting.build_1d_model(page, context, data)
            return {
                "title": model.export_dialog_title,
                "default_name": model.default_export_name,
                "allow_tabular": bool(model.allow_tabular),
            }
        except Exception:
            kind = common.canonical_kind(getattr(page, "page_kind", ""))
            title, name = exporting.DEFAULT_TITLES.get(
                kind, ("导出 1D 曲线结果", f"{kind or 'result_1d'}.mat")
            )
            if not name:
                name = exporting.safe_filename(
                    getattr(page, "title", "") or "result", "result"
                ) + ".mat"
            return {"title": title, "default_name": name, "allow_tabular": True}

    def publication_snapshot(self, page: Any, data: Any = None):
        context = self._denoised_context(page, data, None)
        return exporting.build_1d_publication_snapshot(page, context, data)

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        fmt = str(format_id or "").strip().lower()
        context = self._denoised_context(page, data, None)
        model = exporting.build_1d_model(page, context, data)
        if fmt not in self.export_formats_for(page):
            raise ContractError(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"{self.page_kind} 不支持导出格式：{format_id!r}",
            )
        if fmt in exporting.FIGURE_FORMATS:
            data_bytes = exporting.render_1d_figure_bytes(page, context, fmt)
            return exporting.figure_export_payload(
                data_bytes, page, fmt, fallback="curve"
            )
        export_data, _primary = exporting.build_1d_export_data(page, context, data)
        return exporting.encode_export_payload(
            export_data,
            format_id=fmt,
            suggested_filename=exporting.export_suggested_filename(
                model.default_export_name, fmt
            ),
        )


class EdcCurveProvider(_OneDimensionalPageProvider):
    page_kind = PAGE_KIND_EDC
    display_name = "EDC 曲线"
    supports_time_binding = True

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        return intervals.edc_recomputable(params)

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return _edc_fallback_params(page, params)

    def _build_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        return contexts.build_edc_context(page, data, cancel, ctx=self._ctx)


class SliceDosProvider(_OneDimensionalPageProvider):
    page_kind = PAGE_KIND_SLICE_DOS
    display_name = "切片内强度积分"

    def _build_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        return contexts.build_slice_dos_context(page, data, cancel, ctx=self._ctx)


class EnergyDosProvider(_OneDimensionalPageProvider):
    page_kind = PAGE_KIND_ENERGY_DOS
    display_name = "能级态密度"
    supports_time_binding = True

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        source_params = params.get("source_params")
        return bool(
            isinstance(source_params, Mapping)
            and intervals.canonical_source_kind(params.get("source_page_kind")) is not None
        )

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return _source_fallback_params(page, params)

    def _build_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        return contexts.build_energy_dos_context(page, data, cancel, ctx=self._ctx)


class GenericCurveProvider(_OneDimensionalPageProvider):
    page_kind = PAGE_KIND_GENERIC_CURVE
    display_name = "通用曲线结果"
    requires_source = False
    supports_time_binding = True

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        params = super().deserialize_page(payload, schema_version)
        curve = params.get("base_curve")
        # 早期外部能谱配方按贡献字段保存，读回时转换一次，勿借用当前页面。
        if isinstance(params.get("external_analysis"), Mapping) and isinstance(curve, dict):
            for key, target in (("x", "x_data"), ("y", "y_data"),
                                ("x_label", "xlabel"), ("y_label", "ylabel")):
                if key in curve and target not in curve:
                    curve[target] = curve.pop(key)
        return params

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        return intervals.edc_recomputable(params)

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return _edc_fallback_params(page, params)

    def _validate_params(self, params: Mapping[str, Any]) -> None:
        if normalize_curve_snapshot(params.get("base_curve")) is None:
            raise ValueError("通用曲线结果页缺少有效的曲线快照（base_curve）。")

    def _build_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        return contexts.build_generic_curve_context(page, data, ctx=self._ctx)


# ---------------------------------------------------------------------------
# 自定义交互页：多曲线（比较 / 对数 / 通用曲线组）
# ---------------------------------------------------------------------------


def _curves_line_style(style: Any) -> str:
    mapping = {"solid": "-", "dashed": "--", "dotted": ":", "dashdot": "-."}
    return mapping.get(str(getattr(style, "line_style", "solid") or "solid"), "-")


def _curves_qt_button_name(button: Any) -> str:
    try:
        from PyQt5.QtCore import Qt

        if button == Qt.LeftButton:
            return "left"
        if button == Qt.RightButton:
            return "right"
        if button == Qt.MiddleButton:
            return "middle"
    except Exception:
        pass
    return "none"


def _curves_qt_pressed_button_name(event: Any) -> str:
    getter = getattr(event, "buttons", None)
    if callable(getter):
        try:
            buttons = getter()
            from PyQt5.QtCore import Qt

            for value, name in (
                (Qt.LeftButton, "left"),
                (Qt.RightButton, "right"),
                (Qt.MiddleButton, "middle"),
            ):
                if buttons & value:
                    return name
        except Exception:
            pass
    return "none"


def _curves_qt_modifiers(modifiers: Any) -> frozenset:
    names = set()
    try:
        from PyQt5.QtCore import Qt

        if modifiers & Qt.ShiftModifier:
            names.add("shift")
        if modifiers & Qt.ControlModifier:
            names.add("ctrl")
        if modifiers & Qt.AltModifier:
            names.add("alt")
    except Exception:
        pass
    return frozenset(names)


def _curves_event_position(event: Any) -> Tuple[float, float]:
    for name in ("localPos", "position", "pos"):
        getter = getattr(event, name, None)
        if not callable(getter):
            continue
        try:
            point = getter()
            return float(point.x()), float(point.y())
        except Exception:
            continue
    return 0.0, 0.0


def _draw_curves_overlay_items(axes: Any, items: Sequence[Any]) -> list:
    """把 2D 叠加层原语按数据坐标画到 Matplotlib 坐标轴上，返回新建 artist。"""
    from matplotlib.colors import to_rgba
    from matplotlib.patches import Polygon as MplPolygon

    artists = []
    xlim = axes.get_xlim()
    ylim = axes.get_ylim()
    for item in items:
        style = getattr(item, "style", None)
        if style is None or not bool(getattr(style, "visible", True)):
            continue
        color = str(getattr(style, "color", "#ff8a00") or "#ff8a00")
        alpha = float(getattr(style, "alpha", 1.0))
        line_width = max(0.1, float(getattr(style, "line_width", 1.5)))
        line_style = _curves_line_style(style)
        z_order = float(getattr(style, "z_order", 50))
        fill = bool(getattr(style, "fill", False))
        try:
            rgba = to_rgba(color, alpha=alpha)
        except Exception:
            rgba = (1.0, 0.54, 0.0, alpha)

        if isinstance(item, (Point2D, Handle2D)):
            ux, uy = float(item.data_xy[0]), float(item.data_xy[1])
            if isinstance(item, Handle2D):
                artist = axes.plot(
                    [ux],
                    [uy],
                    marker="s" if style.square_handle else "o",
                    markersize=(
                        (8 if style.square_handle else 6.5)
                        if style.outline_color
                        else max(5.0, float(item.hit_radius_px) * 0.6)
                    ),
                    markerfacecolor=rgba if fill else "none",
                    markeredgecolor=style.outline_color or rgba,
                    markeredgewidth=(
                        1.2 if (style.outline_color and style.square_handle) else line_width
                    ),
                    linestyle="None",
                    zorder=z_order,
                )[0]
            else:
                artist = axes.plot(
                    [ux],
                    [uy],
                    marker="o",
                    markersize=max(3.0, float(item.hit_radius_px) * 0.5),
                    color=rgba,
                    linestyle="None",
                    zorder=z_order,
                )[0]
            artists.append(artist)
        elif isinstance(item, (Polyline2D, Line2D)):
            if isinstance(item, Line2D):
                points = [item.start, item.end]
                closed = False
            else:
                points = list(item.points)
                closed = bool(item.closed)
            xs = [float(point[0]) for point in points]
            ys = [float(point[1]) for point in points]
            if closed and xs:
                xs.append(xs[0])
                ys.append(ys[0])
            artist = axes.plot(
                xs,
                ys,
                color=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )[0]
            artists.append(artist)
        elif isinstance(item, Polygon2D):
            points = [(float(point[0]), float(point[1])) for point in item.points]
            patch = MplPolygon(
                points,
                closed=True,
                facecolor=rgba if fill else "none",
                edgecolor=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )
            axes.add_patch(patch)
            artists.append(patch)
        elif isinstance(item, Rect2D):
            x0, x1 = sorted((float(item.x0), float(item.x1)))
            y0, y1 = sorted((float(item.y0), float(item.y1)))
            patch = MplPolygon(
                [(x0, y0), (x1, y0), (x1, y1), (x0, y1)],
                closed=True,
                facecolor=rgba if fill else "none",
                edgecolor=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )
            if style.outline_color:
                from matplotlib import patheffects

                patch.set_path_effects(
                    [
                        patheffects.Stroke(
                            linewidth=line_width + 2, foreground=style.outline_color
                        ),
                        patheffects.Normal(),
                    ]
                )
            axes.add_patch(patch)
            artists.append(patch)
        elif isinstance(item, Text2D):
            ux, uy = float(item.data_xy[0]), float(item.data_xy[1])
            text_kwargs: Dict[str, Any] = {
                "color": rgba,
                "fontsize": 10 if style.outline_color else 9,
                "fontweight": "normal" if style.outline_color else "bold",
                "va": "bottom",
                "zorder": max(z_order, 100.0),
            }
            try:
                from bandscope.ui import theme

                families = getattr(theme, "MPL_FONT_FAMILIES", None)
                if families:
                    text_kwargs["fontfamily"] = families
            except Exception:
                pass
            artist = axes.text(ux, uy, str(item.text), **text_kwargs)
            if style.outline_color:
                from matplotlib import patheffects

                artist.set_path_effects(
                    [
                        patheffects.Stroke(linewidth=3, foreground=style.outline_color),
                        patheffects.Normal(),
                    ]
                )
            artists.append(artist)
        elif isinstance(item, CurveOverlay2D):
            artist = axes.plot(
                np.asarray(item.x, dtype=np.float64),
                np.asarray(item.y, dtype=np.float64),
                color=rgba,
                linewidth=line_width,
                linestyle=line_style,
                zorder=z_order,
            )[0]
            artists.append(artist)
        elif isinstance(item, ImageOverlay2D):
            ux0, ux1, uy0, uy1 = (float(value) for value in item.extent)
            artist = axes.imshow(
                np.asarray(item.array),
                extent=(min(ux0, ux1), max(ux0, ux1), min(uy0, uy1), max(uy0, uy1)),
                origin="lower",
                aspect=axes.get_aspect(),
                alpha=alpha,
                interpolation="nearest",
                zorder=z_order,
            )
            artists.append(artist)
    try:
        axes.set_xlim(xlim)
        axes.set_ylim(ylim)
    except Exception:
        pass
    return artists


class CurvesViewController:
    """用 Matplotlib 画布呈现 1..N 条曲线的自定义页视图控制器。"""

    def __init__(
        self,
        view_id: str,
        page: Any,
        parent_widget: Any,
        ctx: Any,
        context_builder: Any,
    ) -> None:
        self.view_id = str(view_id or "")
        self._page = page
        self._ctx = ctx
        self._context_builder = context_builder
        self._data_service = None
        if ctx is not None:
            try:
                self._data_service = ctx.get_service(CORE_DATA, required=False)
            except Exception:
                self._data_service = None
        self.disposed = 0
        self._theme = ""
        self._focused = False
        self._overlay_items: Tuple[Any, ...] = ()
        self._overlay_artists: list = []
        self._pointer_sink: Any = None
        self._escape_sink: Any = None
        self._event_bridge: Any = None
        self._build_widget(parent_widget)
        self.render()

    def _build_widget(self, parent_widget: Any) -> None:
        from PyQt5.QtWidgets import QVBoxLayout, QWidget
        from matplotlib.figure import Figure

        from bandscope.ui.mpl_canvas import BandScopeFigureCanvas

        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        self._widget = QWidget(parent)
        layout = QVBoxLayout(self._widget)
        layout.setContentsMargins(0, 0, 0, 0)
        self._figure = Figure(figsize=(5.0, 3.6), dpi=100, constrained_layout=True)
        self._canvas = BandScopeFigureCanvas(self._figure)
        self._axes = self._figure.add_subplot(111)
        layout.addWidget(self._canvas)
        self._curve_zoom = CurveZoomController(self._canvas, self._axes)
        self._curve_zoom_page_key = ""
        self._curve_zoom_captured = False
        self._install_event_filter()

    def widget(self) -> Any:
        return getattr(self, "_widget", None)

    def _compute_context(self) -> Optional[Mapping[str, Any]]:
        try:
            context = self._context_builder(self._page, self._data_service, None)
        except Exception:
            return None
        return recompute.apply_curve_denoise(self._ctx, self._page, context)

    def render(self) -> None:
        if self.disposed or getattr(self, "_axes", None) is None:
            return
        context = self._compute_context()
        axes = self._axes
        axes.clear()
        self._overlay_artists = []
        if not isinstance(context, Mapping):
            self._clear_curve_zoom()
            if getattr(self, "_canvas", None) is not None:
                self._canvas.draw_idle()
            return
        try:
            from bandscope.ui import theme

            axes.set_facecolor(theme.CANVAS_BG)
            text_color = theme.TEXT_1
            grid_color = theme.BORDER_HEX
            font_family = theme.MPL_FONT_FAMILIES
        except Exception:
            font_family = "sans-serif"
            axes.set_facecolor("#1b1d21")
            text_color = "#e6e6e6"
            grid_color = "#3a3d42"
        palette = ("#4FC3F7", "#FFB74D", "#81C784", "#BA68C8", "#F06292", "#FFD54F")
        params = page_params(self._page)
        flip = bool(params.get("e_flipped", False)) and str(context.get("x_axis_key") or "") == "E"
        curves = [context] if context.get("view") == "1d" else list(context.get("curves") or ())
        # 比较页允许各曲线的采样区间不同。共用镜像轴才能让同一能量的峰保持对齐。
        mirror = curve_mirror_offset(
            curve.get("x_data") for curve in curves if isinstance(curve, Mapping)
        ) if flip else None
        series = []
        for index, curve in enumerate(curves):
            if not isinstance(curve, Mapping):
                continue
            x_values = np.asarray(curve.get("x_data"), dtype=np.float64).reshape(-1)
            y_values = np.asarray(curve.get("y_data"), dtype=np.float64).reshape(-1)
            if mirror is not None:
                x_values = mirror - x_values
            single_point = np.count_nonzero(np.isfinite(x_values) & np.isfinite(y_values)) == 1
            axes.plot(
                x_values,
                y_values,
                color=palette[index % len(palette)],
                linewidth=1.6,
                marker="o" if single_point else None,
                markersize=4.0,
                label=(f"Curve {index + 1}" if index in context.get("automatic_curve_labels", ())
                       else str(curve.get("label") or "")),
            )
            series.append((x_values, y_values))
        title = str(context.get("title") or getattr(self._page, "title", "") or "")
        axes.set_title(title, color=text_color, fontsize=10, fontfamily=font_family)
        axes.set_xlabel(str(context.get("xlabel") or ""), color=text_color, fontfamily=font_family)
        axes.set_ylabel(str(context.get("ylabel") or ""), color=text_color, fontfamily=font_family)
        axes.tick_params(colors=text_color, labelsize=8)
        axes.grid(True, color=grid_color, linewidth=0.5, alpha=0.35)
        for spine in axes.spines.values():
            spine.set_color(grid_color)
        if len(curves) > 1:
            axes.legend(prop={"family": font_family, "size": 8}, frameon=False, labelcolor=text_color)
        self._capture_curve_zoom_baseline(series)
        if getattr(self, "_canvas", None) is not None:
            try:
                self._canvas.draw()
            except Exception:
                pass
        self._redraw_overlays()

    # ---- 曲线页缩放 / 平移 / 缩略图（可选能力；画布服务按 hasattr 探测） ----
    def _capture_curve_zoom_baseline(self, series: Any) -> None:
        """采集缩放基线（首次 / 换页复位，同页刷新保留倍率）。"""
        page_key = str(getattr(self._page, "page_id", "") or "")
        new_page = (not self._curve_zoom_captured) or page_key != self._curve_zoom_page_key
        self._curve_zoom_page_key = page_key
        self._curve_zoom_captured = True
        try:
            self._curve_zoom.capture_baseline(new_page=new_page, series=series)
        except Exception:  # noqa: BLE001 - 缩放不可用不得影响曲线绘制
            pass

    def _clear_curve_zoom(self) -> None:
        self._curve_zoom_captured = False
        self._curve_zoom_page_key = ""
        try:
            self._curve_zoom.clear()
        except Exception:  # noqa: BLE001
            pass

    def curve_zoom_snapshot(self) -> Dict[str, Any]:
        return self._curve_zoom.snapshot()

    def set_curve_zoom_ratio(self, ratio_x: Any, ratio_y: Any) -> bool:
        """写入横 / 纵轴放大倍率；本视图当前没有曲线时返回 False。"""
        if not self._curve_zoom.available():
            return False
        self._curve_zoom.set_ratio(ratio_x, ratio_y)
        return True

    def reset_curve_zoom(self) -> bool:
        """回到放大前的视图；本视图当前没有曲线时返回 False。"""
        if not self._curve_zoom.available():
            return False
        self._curve_zoom.reset()
        return True

    def set_curve_zoom_listener(self, listener: Any) -> None:
        self._curve_zoom.set_listener(listener)

    # ---- 自定义页工具通道（PageViewController 可选钩子） ----------------
    @property
    def overlay_artists(self) -> Tuple[Any, ...]:
        return tuple(self._overlay_artists)

    def set_overlay_items(self, items: Any) -> None:
        self._overlay_items = tuple(items or ())
        self._redraw_overlays()

    def _clear_overlay_artists(self) -> None:
        for artist in self._overlay_artists:
            try:
                remove = getattr(artist, "remove", None)
                if callable(remove):
                    remove()
            except Exception:
                pass
        self._overlay_artists = []

    def _redraw_overlays(self) -> None:
        if self.disposed:
            return
        axes = getattr(self, "_axes", None)
        canvas = getattr(self, "_canvas", None)
        if axes is None:
            return
        had_artists = bool(self._overlay_artists)
        self._clear_overlay_artists()
        if not self._overlay_items:
            if had_artists and canvas is not None:
                try:
                    canvas.draw_idle()
                except Exception:
                    pass
            return
        try:
            self._overlay_artists = _draw_curves_overlay_items(axes, self._overlay_items)
        except Exception:
            self._overlay_artists = []
        if canvas is not None:
            try:
                canvas.draw_idle()
            except Exception:
                pass

    # ---- 视口 ↔ 数据坐标映射（与 PointerEvent2D.viewport_xy 同口径） ----
    def _pixel_ratio(self) -> float:
        canvas = getattr(self, "_canvas", None)
        getter = getattr(canvas, "devicePixelRatioF", None) if canvas is not None else None
        try:
            ratio = float(getter()) if callable(getter) else 1.0
        except Exception:
            ratio = 1.0
        return ratio if ratio > 0.0 else 1.0

    def _figure_size_px(self) -> Tuple[float, float]:
        figure = getattr(self, "_figure", None)
        if figure is not None:
            try:
                width_in, height_in = figure.get_size_inches()
                dpi = float(figure.dpi)
                if float(width_in) > 0.0 and float(height_in) > 0.0 and dpi > 0.0:
                    return float(width_in) * dpi, float(height_in) * dpi
            except Exception:
                pass
        canvas = getattr(self, "_canvas", None)
        ratio = self._pixel_ratio()
        try:
            return float(canvas.width()) * ratio, float(canvas.height()) * ratio
        except Exception:
            return 0.0, 0.0

    def _viewport_to_display(self, vx: float, vy: float) -> Tuple[float, float]:
        ratio = self._pixel_ratio()
        _width, height = self._figure_size_px()
        return float(vx) * ratio, height - float(vy) * ratio

    def _display_to_viewport(self, px: float, py: float) -> Tuple[float, float]:
        ratio = self._pixel_ratio()
        _width, height = self._figure_size_px()
        return float(px) / ratio, (height - float(py)) / ratio

    def _ensure_renderer(self) -> Any:
        canvas = getattr(self, "_canvas", None)
        if canvas is None:
            return None
        getter = getattr(canvas, "get_renderer", None)
        renderer = None
        try:
            if callable(getter):
                renderer = getter()
        except Exception:
            renderer = None
        if renderer is None:
            try:
                canvas.draw()
            except Exception:
                return None
            try:
                if callable(getter):
                    renderer = getter()
            except Exception:
                renderer = None
            if renderer is None:
                renderer = getattr(canvas, "renderer", None)
        return renderer

    def _in_axes(self, vx: float, vy: float) -> bool:
        axes = getattr(self, "_axes", None)
        if axes is None:
            return False
        px, py = self._viewport_to_display(vx, vy)
        try:
            renderer = self._ensure_renderer()
            if renderer is None:
                return False
            bbox = axes.get_window_extent(renderer)
        except Exception:
            return False
        eps = 1e-7
        return bool(
            bbox.x0 - eps <= px <= bbox.x1 + eps
            and bbox.y0 - eps <= py <= bbox.y1 + eps
        )

    def _viewport_to_data(
        self, vx: float, vy: float, *, require_axes: bool
    ) -> Optional[Tuple[float, float]]:
        import math

        axes = getattr(self, "_axes", None)
        if axes is None:
            return None
        try:
            if require_axes and not self._in_axes(vx, vy):
                return None
            self._ensure_renderer()
            px, py = self._viewport_to_display(vx, vy)
            inverse = axes.transData.inverted()
            x, y = inverse.transform((px, py))
        except Exception:
            return None
        x_value, y_value = float(x), float(y)
        if not (math.isfinite(x_value) and math.isfinite(y_value)):
            return None
        return x_value, y_value

    def map_viewport_to_data(self, vx: float, vy: float) -> Optional[Tuple[float, float]]:
        return self._viewport_to_data(float(vx), float(vy), require_axes=True)

    def map_viewport_to_data_unconstrained(
        self, vx: float, vy: float
    ) -> Optional[Tuple[float, float]]:
        return self._viewport_to_data(float(vx), float(vy), require_axes=False)

    def map_data_to_viewport(self, x: float, y: float) -> Optional[Tuple[float, float]]:
        import math

        axes = getattr(self, "_axes", None)
        if axes is None:
            return None
        try:
            self._ensure_renderer()
            px, py = axes.transData.transform((float(x), float(y)))
            vx, vy = self._display_to_viewport(float(px), float(py))
        except Exception:
            return None
        if not (math.isfinite(vx) and math.isfinite(vy)):
            return None
        return vx, vy

    def pixel_tolerance_data(
        self, vx: float, vy: float, *, half_pixel: float = 0.5
    ) -> Tuple[float, float]:
        base = self._viewport_to_data(float(vx), float(vy), require_axes=False)
        along_x = self._viewport_to_data(
            float(vx) + float(half_pixel), float(vy), require_axes=False
        )
        along_y = self._viewport_to_data(
            float(vx), float(vy) + float(half_pixel), require_axes=False
        )
        if base is None or along_x is None or along_y is None:
            return 0.0, 0.0
        dx = max(abs(along_x[0] - base[0]), abs(along_y[0] - base[0]))
        dy = max(abs(along_x[1] - base[1]), abs(along_y[1] - base[1]))
        if not (np.isfinite(dx) and np.isfinite(dy)):
            return 0.0, 0.0
        return float(dx), float(dy)

    # ---- 指针事件转发与 Esc --------------------------------------------
    def set_pointer_sink(self, dispatch: Any, escape: Any = None) -> None:
        self._pointer_sink = dispatch if callable(dispatch) else None
        self._escape_sink = escape if callable(escape) else None

    def _install_event_filter(self) -> None:
        canvas = getattr(self, "_canvas", None)
        if canvas is None:
            return
        try:
            from PyQt5.QtCore import QObject, Qt

            controller = self

            class _CurvesEventBridge(QObject):
                def eventFilter(self, watched, event):  # noqa: N802 - Qt 命名
                    try:
                        return bool(controller._filter_qt_event(watched, event))
                    except Exception:
                        return False

            self._event_bridge = _CurvesEventBridge(canvas)
            canvas.setFocusPolicy(Qt.StrongFocus)
            canvas.installEventFilter(self._event_bridge)
        except Exception:
            self._event_bridge = None

    def _detach_event_filter(self) -> None:
        canvas = getattr(self, "_canvas", None)
        bridge = getattr(self, "_event_bridge", None)
        self._event_bridge = None
        if canvas is not None and bridge is not None:
            try:
                canvas.removeEventFilter(bridge)
            except Exception:
                pass
        if bridge is not None:
            try:
                bridge.setParent(None)
                bridge.deleteLater()
            except Exception:
                pass

    def _filter_qt_event(self, watched: Any, event: Any) -> bool:
        canvas = getattr(self, "_canvas", None)
        if self.disposed or canvas is None or watched is not canvas:
            return False
        try:
            from PyQt5.QtCore import QEvent, Qt

            event_type = event.type()
            if event_type == QEvent.KeyPress and event.key() == Qt.Key_Escape:
                if callable(self._escape_sink):
                    return bool(self._escape_sink())
                return False
            if event_type == QEvent.MouseButtonPress:
                # 与内置渲染面一致：右键按下留给上下文菜单，不派发给工具。
                if event.button() == Qt.RightButton:
                    return False
                phase = "press"
            elif event_type == QEvent.MouseButtonDblClick:
                phase = "double_click"
            elif event_type == QEvent.MouseMove:
                phase = "move"
            elif event_type == QEvent.MouseButtonRelease:
                phase = "release"
            elif event_type == QEvent.Wheel:
                phase = "wheel"
            else:
                return False
            sink = self._pointer_sink
            if not callable(sink):
                return False
            if phase in ("press", "double_click"):
                try:
                    canvas.setFocus()
                except Exception:
                    pass
            vx, vy = _curves_event_position(event)
            if phase in ("press", "double_click", "release"):
                button = _curves_qt_button_name(event.button())
            elif phase == "move":
                button = _curves_qt_pressed_button_name(event)
            else:
                button = "none"
            modifiers = _curves_qt_modifiers(event.modifiers())
            wheel_delta = 0.0
            if phase == "wheel":
                try:
                    wheel_delta = float(event.angleDelta().y()) / 120.0
                except Exception:
                    wheel_delta = 0.0
            action = sink(phase, button, modifiers, (vx, vy), wheel_delta)
            if action is EventAction.CONSUME:
                return True
            try:
                return EventAction(action) is EventAction.CONSUME
            except Exception:
                return False
        except Exception:
            return False

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1, "view_id": self.view_id}

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        return None

    def on_theme_changed(self, theme_name: str) -> None:
        self._theme = str(theme_name or "")
        axes = getattr(self, "_axes", None)
        figure = getattr(self, "_figure", None)
        canvas = getattr(self, "_canvas", None)
        if axes is None or figure is None:
            return
        try:
            from bandscope.ui import theme

            bg = theme.CANVAS_BG
            text_color = theme.TEXT_1
            grid_color = theme.BORDER_HEX
        except Exception:
            bg = "#1b1d21"
            text_color = "#e6e6e6"
            grid_color = "#3a3d42"
        figure.set_facecolor(bg)
        axes.set_facecolor(bg)
        axes.title.set_color(text_color)
        axes.xaxis.label.set_color(text_color)
        axes.yaxis.label.set_color(text_color)
        axes.tick_params(colors=text_color)
        axes.grid(True, color=grid_color, linewidth=0.5, alpha=0.35)
        for spine in axes.spines.values():
            spine.set_color(grid_color)
        legend = axes.get_legend()
        if legend is not None:
            for text in legend.get_texts():
                text.set_color(text_color)
        if canvas is not None:
            sync_bg = getattr(canvas, "sync_background", None)
            if callable(sync_bg):
                sync_bg()
            canvas.draw_idle()

    def on_view_focus_changed(self, focused: bool) -> None:
        self._focused = bool(focused)

    def on_page_updated(self, page: Any) -> None:
        if page is not None:
            self._page = page
        self.render()

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed += 1
        self._detach_event_filter()
        try:
            self._curve_zoom.dispose()
        except Exception:  # noqa: BLE001
            pass
        self._overlay_items = ()
        self._overlay_artists = []
        self._pointer_sink = None
        self._escape_sink = None
        try:
            if getattr(self, "_figure", None) is not None:
                self._figure.clear()
        except Exception:
            pass
        self._figure = None
        self._axes = None
        self._canvas = None
        widget = getattr(self, "_widget", None)
        self._widget = None
        if widget is not None:
            try:
                widget.deleteLater()
            except Exception:
                pass
        self._data_service = None
        self._ctx = None


class _CurveCollectionProviderBase(_TimeIntervalBindableMixin):
    """多曲线 / 比较 / 对数页型的公共自定义控件提供者。"""

    page_kind = ""
    display_name = "曲线结果"
    requires_source = True
    can_duplicate = True
    surface_kind = "custom_widget"
    export_formats = SUPPORTED_FORMATS_1D
    _ctx: Any = None

    def _denoised_context(self, page: Any, data: Any, cancel: Any = None) -> Dict[str, Any]:
        context = self.compute_context(page, data, cancel)
        return recompute.apply_curve_denoise(self._ctx, page, context)

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {})) if isinstance(init_args, Mapping) else {}
        return params

    def compute_context(self, page: Any, data: Any, cancel: Any = None) -> Dict[str, Any]:
        raise NotImplementedError

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        return self._denoised_context(page, data, cancel)

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        return CurvesViewController(
            view_id, page, parent_widget, ctx, self.compute_context
        )

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return copy.deepcopy(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {})) if isinstance(payload, Mapping) else {}

    def export_formats_for(self, page: Any) -> Tuple[str, ...]:
        try:
            context = self.compute_context(page, None, None)
            model = exporting.build_1d_model(page, context, None)
            if not model.exportable_data:
                return tuple(fmt for fmt in self.export_formats if fmt in exporting.FIGURE_FORMATS)
            allow = bool(model.allow_tabular)
        except Exception:
            allow = True
        if allow:
            return tuple(self.export_formats)
        return tuple(fmt for fmt in self.export_formats if fmt not in ("csv", "txt"))

    def export_dialog_info(self, page: Any, data: Any = None) -> Dict[str, Any]:
        try:
            context = self.compute_context(page, data, None)
            model = exporting.build_1d_model(page, context, data)
            return {
                "title": model.export_dialog_title,
                "default_name": model.default_export_name,
                "allow_tabular": bool(model.allow_tabular),
            }
        except Exception:
            kind = common.canonical_kind(getattr(page, "page_kind", ""))
            title, name = exporting.DEFAULT_TITLES.get(
                kind, ("导出曲线结果", f"{kind or 'curves'}.mat")
            )
            if not name:
                name = exporting.safe_filename(
                    getattr(page, "title", "") or "curves", "curves"
                ) + ".mat"
            return {"title": title, "default_name": name, "allow_tabular": True}

    def publication_snapshot(self, page: Any, data: Any = None):
        context = self._denoised_context(page, data, None)
        return exporting.build_1d_publication_snapshot(page, context, data)

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        fmt = str(format_id or "").strip().lower()
        context = self._denoised_context(page, data, None)
        model = exporting.build_1d_model(page, context, data)
        if fmt not in self.export_formats_for(page):
            raise ContractError(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"{self.page_kind} 不支持导出格式：{format_id!r}",
            )
        if fmt in exporting.FIGURE_FORMATS:
            data_bytes = exporting.render_1d_figure_bytes(page, context, fmt)
            return exporting.figure_export_payload(
                data_bytes, page, fmt, fallback="curves"
            )
        export_data, _primary = exporting.build_1d_export_data(page, context, data)
        return exporting.encode_export_payload(
            export_data,
            format_id=fmt,
            suggested_filename=exporting.export_suggested_filename(
                model.default_export_name, fmt
            ),
        )


class CurveComparisonProvider(_CurveCollectionProviderBase):
    page_kind = PAGE_KIND_CURVE_COMPARISON
    display_name = "曲线比较"
    supports_time_binding = True

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        return intervals.edc_recomputable(params, require_edc_kind=True)

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return _edc_fallback_params(page, params)

    def compute_context(self, page: Any, data: Any, cancel: Any = None) -> Dict[str, Any]:
        return contexts.build_curve_comparison_context(page, cancel, data=data, ctx=self._ctx)


class LogCurveProvider(_CurveCollectionProviderBase):
    page_kind = PAGE_KIND_LOG_CURVE
    display_name = "对数曲线"
    requires_source = False
    supports_time_binding = True

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        return intervals.edc_recomputable(
            params, require_edc_kind=True, require_log10=True
        )

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return _edc_fallback_params(page, params)

    def compute_context(self, page: Any, data: Any, cancel: Any = None) -> Dict[str, Any]:
        return contexts.build_log_curve_context(page, cancel, data=data, ctx=self._ctx)


class GenericCurvesProvider(_CurveCollectionProviderBase):
    page_kind = PAGE_KIND_GENERIC_CURVES
    display_name = "通用曲线组结果"
    requires_source = False
    accepts_measured_series = True
    supports_time_binding = True

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        # 通用曲线组快照没有逐曲线选区元数据，来源不可重算。
        return False

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return _edc_fallback_params(page, params)

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = super().create_initial_params(init_args, ctx)
        if normalize_curves(params) is None:
            raise ValueError("通用曲线组结果页缺少有效的曲线组快照（curves）。")
        return params

    def compute_context(self, page: Any, data: Any, cancel: Any = None) -> Dict[str, Any]:
        return contexts.build_generic_curves_context(page, ctx=self._ctx)


# ---------------------------------------------------------------------------
# 二维结果页：二阶导 / 通用二维结果
# ---------------------------------------------------------------------------


class SecondDerivativeProvider:
    page_kind = PAGE_KIND_SECOND_DERIVATIVE
    display_name = "二阶导"
    requires_source = True
    can_duplicate = True
    surface_kind = "2d"
    _ctx: Any = None

    def freeze_volume_params(self, page):
        """供切片提供者保存的三维配方，排除体数组与显示状态。"""
        params = page_params(page)
        source = params.get("source_params")
        if self.surface_kind_for(page) != "3d":
            return None
        if not isinstance(source, Mapping) or intervals.canonical_source_kind(params.get("source_page_kind")) != "home":
            raise ValueError("旧三维二阶导页缺少来源参数，请从主页重新生成。")
        recipe = {
            "page_kind": self.page_kind, "page_id": page.page_id, "source_view": "3d",
            "source_params": copy.deepcopy(source), "threshold": self._threshold(params),
        }
        for key in ("source_page_id", "source_page_kind", "source_rotation_angle", "derivative_axis"):
            if key in params:
                recipe[key] = params[key]
        time_keys = ("frame_index", "time_range", "time_interval")
        timing = params if any(params.get(key) is not None for key in time_keys) else source
        for key in time_keys:
            if key in timing:
                recipe[key] = copy.deepcopy(timing[key])
        return recipe

    def compute_frozen_volume(self, consumer, data, recipe, settings):
        """重放三维二阶导，再由切片提供者沿轴积分或采样路径。"""
        if (intervals.canonical_source_kind(recipe.get("source_page_kind")) != "home"
                or not isinstance(recipe.get("source_params"), Mapping)
                or recipe.get("derivative_axis") not in SPATIAL_KEYS
                or "threshold" not in recipe or not recipe.get("page_id")):
            raise ValueError("三维二阶导来源参数不完整，请重新生成切片。")
        params = dict(recipe)
        source = dict(recipe["source_params"])
        for key in ("time_interval", "time_range", "frame_index"):
            source[key] = params[key] = settings.get(key)
        params["source_params"] = source
        info = recompute.recompute_second_derivative_context(
            consumer, params, data, ctx=self._ctx, force=True
        )
        if not info or info.get("view") != "3d":
            raise ValueError("三维二阶导重算失败，已停止生成下游切片。")
        volume = self._volume_snapshot(consumer, params, info)
        return recompute.apply_ancestor_denoise(self._ctx, consumer, recipe["page_id"], volume)

    def _denoised_derivative_info(self, page: Any, info: Mapping[str, Any]) -> Dict[str, Any]:
        out = dict(info)
        if self._ctx is None or page is None:
            return out
        pid = str(getattr(page, "page_id", "") or "")
        if not pid:
            return out
        try:
            pipeline = self._ctx.get_service("builtin.denoise.pipeline", required=False)
            apply_fn = getattr(pipeline, "apply_page_transform", None)
            if not callable(apply_fn):
                return out
            if str(out.get("view") or "") == "3d" and out.get("data") is not None:
                arr3 = np.ascontiguousarray(np.asarray(out["data"], dtype=np.float32))
                probe = DataSnapshot(
                    scope=DataScope.DISPLAYED_CURRENT,
                    kind=DataKind.VOLUME_3D,
                    source_id=str(getattr(page, "source_id", "") or ""),
                    array=arr3,
                    axes=(
                        common.make_axis_spec("X", out["coords"]["X"]),
                        common.make_axis_spec("Y", out["coords"]["Y"]),
                        common.make_axis_spec("E", out["coords"]["E"]),
                    ),
                    data_generation=0,
                    page_id=pid,
                )
                transformed = apply_fn(pid, probe)
                if isinstance(transformed, DataSnapshot) and transformed.array.shape == arr3.shape:
                    out["data"] = np.asarray(transformed.array, dtype=np.float64)
                    t_meta = getattr(transformed, "metadata", None)
                    if isinstance(t_meta, Mapping) and "page_denoise_applied_id" in t_meta:
                        out["page_denoise_applied_id"] = t_meta["page_denoise_applied_id"]
                        if "denoise_execution" in t_meta:
                            out["denoise_execution"] = copy.deepcopy(t_meta["denoise_execution"])
            elif out.get("data_xy") is not None:
                arr2 = np.ascontiguousarray(np.asarray(out["data_xy"], dtype=np.float32).T)
                probe = DataSnapshot(
                    scope=DataScope.DISPLAYED_CURRENT,
                    kind=DataKind.MAP_2D,
                    source_id=str(getattr(page, "source_id", "") or ""),
                    array=arr2,
                    axes=(
                        common.make_axis_spec((out.get("plot_axes") or {}).get("x_key", "X"), out["x_values"]),
                        common.make_axis_spec("E", out["y_values"]),
                    ),
                    data_generation=0,
                    page_id=pid,
                )
                transformed = apply_fn(pid, probe)
                if isinstance(transformed, DataSnapshot) and transformed.array.shape == arr2.shape:
                    out["data_xy"] = np.ascontiguousarray(np.asarray(transformed.array, dtype=np.float64).T)
                    t_meta = getattr(transformed, "metadata", None)
                    if isinstance(t_meta, Mapping) and "page_denoise_applied_id" in t_meta:
                        out["page_denoise_applied_id"] = t_meta["page_denoise_applied_id"]
                        if "denoise_execution" in t_meta:
                            out["denoise_execution"] = copy.deepcopy(t_meta["denoise_execution"])
        except Exception:
            pass
        return out

    def surface_kind_for(self, page):
        """由 3D 来源创建的二阶导页是 3D 面；2D 切片来源保持 2D 面。"""

        params = getattr(page, "provenance", {}) or {}
        page_params = params.get("params") if isinstance(params, Mapping) else None
        page_params = page_params if isinstance(page_params, Mapping) else {}
        if str(page_params.get("source_view") or "") == "3d":
            return "3d"
        snapshot = page_params.get("derivative_snapshot")
        if isinstance(snapshot, Mapping) and str(snapshot.get("view") or "") == "3d":
            return "3d"
        return "2d"
    export_formats = SUPPORTED_FORMATS_2D

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {})) if isinstance(init_args, Mapping) else {}
        params.setdefault("derivative_axis", "E")
        if "threshold" in params:
            try:
                params["threshold"] = float(params.get("threshold") or 0.0)
            except (TypeError, ValueError) as exc:
                raise ValueError("二阶导阈值必须是有限数值。") from exc
        return params

    @staticmethod
    def _threshold(params: Mapping[str, Any]) -> float:
        nested = params.get("second_derivative_params")
        raw = None
        if isinstance(nested, Mapping) and nested.get("threshold") is not None:
            raw = nested.get("threshold")
        elif params.get("threshold") is not None:
            raw = params.get("threshold")
        try:
            return float(raw or 0.0)
        except (TypeError, ValueError):
            return 0.0

    @staticmethod
    def _frozen_3d_context(frozen: Mapping[str, Any], params: Mapping[str, Any], threshold: float) -> Dict[str, Any]:
        data3d = np.asarray(frozen.get("data"), dtype=np.float64)
        x_values = np.asarray(frozen.get("x"), dtype=np.float64).reshape(-1)
        y_values = np.asarray(frozen.get("y"), dtype=np.float64).reshape(-1)
        e_values = np.asarray(frozen.get("e"), dtype=np.float64).reshape(-1)
        expected_shape = (x_values.size, y_values.size, e_values.size)
        if data3d.ndim != 3 or data3d.shape != expected_shape:
            raise ValueError("冻结三维二阶导数据形状与坐标不一致。")
        return {
            "view": "3d",
            "data": data3d,
            "coords": {"X": x_values, "Y": y_values, "E": e_values},
            "x_values": x_values,
            "y_values": y_values,
            "e_values": e_values,
            "x_label": str(frozen.get("x_label") or "Kx"),
            "x_unit": str(frozen.get("x_unit") or ""),
            "y_label": str(frozen.get("y_label") or "Ky"),
            "y_unit": str(frozen.get("y_unit") or ""),
            "e_label": str(frozen.get("e_label") or "E"),
            "e_unit": str(frozen.get("e_unit") or ""),
            "derivative_axis": str(
                frozen.get("derivative_axis") or params.get("derivative_axis") or "E"
            ),
            "threshold": threshold,
        }

    def derivative_context(self, page: Any, data: Any, cancel: Any = None) -> Dict[str, Any]:
        params = page_params(page)
        frozen = params.get("derivative_snapshot")
        has_snapshot = isinstance(frozen, Mapping) and frozen.get("data") is not None
        if data is not None:
            recomputed = recompute.recompute_second_derivative_context(
                page, params, data, cancel, ctx=self._ctx, force=not has_snapshot
            )
            if recomputed is not None:
                return recomputed
            if intervals.time_override_interval(params) is not None:
                raise ValueError("此二阶导页缺少重算所需的来源参数，无法应用新的时间区间。")
            if not has_snapshot and params.get("source_page_kind") in recompute.SLICE_KINDS:
                raise ValueError("无法还原二阶导来源，请重新生成切片。")
        threshold = self._threshold(params)
        if has_snapshot:
            if str(frozen.get("view") or "") == "3d":
                return self._frozen_3d_context(frozen, params, threshold)
            data_xy = np.asarray(frozen.get("data"), dtype=np.float64)
            x_values = np.asarray(frozen.get("x"), dtype=np.float64).reshape(-1)
            y_values = np.asarray(frozen.get("y"), dtype=np.float64).reshape(-1)
            if data_xy.ndim != 2 or data_xy.shape != (x_values.size, y_values.size):
                raise ValueError("冻结二阶导数据形状与坐标不一致。")
            return {
                "path_metadata": frozen.get("path_metadata"),
                "data_xy": data_xy,
                "x_values": x_values,
                "y_values": y_values,
                "x_label": str(frozen.get("x_label") or "Kx"),
                "x_unit": str(frozen.get("x_unit") or ""),
                "y_label": str(frozen.get("y_label") or "E"),
                "y_unit": str(frozen.get("y_unit") or ""),
                "plot_axes": dict(frozen.get("plot_axes") or {}),
                "threshold": threshold,
            }
        if data is None:
            raise ValueError("二阶导渲染需要 core.data 服务。")
        source_page_id = params.get("source_page_id")
        source_params = params.get("source_params")
        source_params = source_params if isinstance(source_params, Mapping) else params
        if not source_page_id:
            raise ValueError("二阶导来源页缺失。")
        try:
            snapshot = data.capture_view_data(
                page_id=str(source_page_id), scope="displayed_current"
            )
        except Exception as exc:
            raise ValueError(f"无法读取二阶导来源页面：{exc}") from exc
        source_context = contexts.context_from_snapshot(
            snapshot, source_params, apply_page_crop=True
        )
        if str(source_context.get("view") or "") == "3d":
            axis = contexts.normalize_derivative_axis(
                params.get("derivative_axis"), "E"
            )
            info = contexts.compute_second_derivative_map(
                source_context, threshold=threshold, derivative_axis=axis
            )
            axis_meta = source_context.get("axis_meta") or {}
            return {
                "view": "3d",
                "data": info["data"],
                "coords": info["coords"],
                "x_values": info["x_values"],
                "y_values": info["y_values"],
                "e_values": info["e_values"],
                "x_label": str((axis_meta.get("X") or {}).get("label") or "Kx"),
                "x_unit": str((axis_meta.get("X") or {}).get("unit") or ""),
                "y_label": str((axis_meta.get("Y") or {}).get("label") or "Ky"),
                "y_unit": str((axis_meta.get("Y") or {}).get("unit") or ""),
                "e_label": str((axis_meta.get("E") or {}).get("label") or "E"),
                "e_unit": str((axis_meta.get("E") or {}).get("unit") or ""),
                "derivative_axis": axis,
                "threshold": threshold,
            }
        info = contexts.compute_second_derivative_map(source_context, threshold=threshold)
        axes = snapshot_axes_by_role(snapshot)
        momentum_key = str(info["plot_axes"].get("x_key") or "Y")
        output_key = str(info["plot_axes"].get("y_key") or "E")
        x_axis = axes.get(momentum_key)
        y_axis = axes.get(output_key)
        x_label = str(getattr(x_axis, "label", "") or momentum_key)
        x_unit = str(getattr(x_axis, "unit", "") or "")
        y_label = str(getattr(y_axis, "label", "") or "E")
        y_unit = str(getattr(y_axis, "unit", "") or "")
        return {
            "data_xy": info["data_xy"],
            "x_values": info["x_values"],
            "y_values": info["y_values"],
            "plot_axes": dict(info.get("plot_axes") or {}),
            "slice_info": dict(source_context.get("slice_info") or {}),
            "x_label": x_label,
            "x_unit": x_unit,
            "y_label": y_label,
            "y_unit": y_unit,
            "threshold": threshold,
        }


    @staticmethod
    def _axis_binding_source(params: Mapping[str, Any]):
        source_params = params.get("source_params")
        if not isinstance(source_params, Mapping):
            return None
        source_kind = intervals.canonical_source_kind(params.get("source_page_kind"))
        if source_kind in ("axis_integral", "axis_integral_crop"):
            try:
                axis_index = int(source_params.get("axis_index"))
            except (TypeError, ValueError):
                return None
            if axis_index not in (0, 1):
                return None
            return source_kind, axis_index, SPATIAL_KEYS[axis_index]
        if source_kind == "home":
            slice_axis = source_params.get("slice_axis")
            info = source_params.get("slice_info")
            if slice_axis is None and isinstance(info, Mapping):
                slice_axis = info.get("axis")
            if slice_axis is None:
                interval_state = source_params.get("axis_interval")
                if isinstance(interval_state, Mapping):
                    key = str(interval_state.get("axis_key") or "").strip().upper()
                    if key in ("X", "Y"):
                        return source_kind, SPATIAL_KEYS.index(key), key
                return None
            try:
                if isinstance(slice_axis, str):
                    axis_index = SPATIAL_KEYS.index(slice_axis.strip().upper())
                else:
                    axis_index = int(slice_axis)
            except (TypeError, ValueError):
                return None
            if axis_index not in (0, 1):
                return None
            return source_kind, axis_index, SPATIAL_KEYS[axis_index]
        return None

    @staticmethod
    def _read_axis_interval(params, source_params, space, role):
        def from_mapping(raw):
            if not isinstance(raw, Mapping):
                return None
            try:
                candidate = AxisInterval.from_dict(copy.deepcopy(dict(raw)), default_axis_key=role)
            except Exception:
                return None
            if candidate is None or str(candidate.axis_key or role) != role:
                return None
            candidate.set_bounds(space.minimum, space.maximum)
            if candidate.length == 0.0:
                candidate.set_locked(True)
            return candidate

        def from_indices(params_map):
            coords = np.asarray(space.coords, dtype=np.float64).reshape(-1)
            if not coords.size:
                return None
            raw = None
            for key in ("integral_low", "slice_index", "low"):
                if params_map.get(key) is not None and not isinstance(params_map.get(key), bool):
                    raw = params_map.get(key)
                    break
            if raw is None:
                info = params_map.get("slice_info")
                if isinstance(info, Mapping) and info.get("index") is not None:
                    raw = info.get("index")
            if raw is None:
                return None
            try:
                low = int(raw)
                up_raw = params_map.get("integral_up", params_map.get("up", params_map.get("slice_index", raw)))
                up = int(up_raw)
            except (TypeError, ValueError):
                return None
            low, up = sorted((low, up))
            candidate = AxisInterval.from_indices(
                coords, low, up, locked=(low == up), axis_key=role
            )
            if candidate is not None:
                candidate.set_bounds(space.minimum, space.maximum)
            return candidate

        for params_map in (params, source_params):
            interval = from_mapping(params_map.get("axis_interval"))
            if interval is not None:
                return interval
            interval = from_indices(params_map)
            if interval is not None:
                return interval
        return space.as_interval()

    def _axis_interval_binding(self, page: Any, axes: Any, params: Mapping[str, Any]):
        resolved = self._axis_binding_source(params)
        if resolved is None:
            return None
        source_kind, axis_index, role = resolved
        source_params = params["source_params"]
        calibration = (source_params.get("frozen_spatial_axes") or {}).get(role)
        if calibration:
            space = intervals.axis_space_from_spec(common.make_axis_spec(role, **calibration), key=role)
        else:
            space = intervals.spatial_space_from_axes(axes, role)
        if space is None:
            return None
        interval = self._read_axis_interval(params, source_params, space, role)

        def write(new_interval, _space=space, _role=role, _source_kind=source_kind):
            coords = np.asarray(_space.coords, dtype=np.float64).reshape(-1)
            if coords.size:
                low, up = new_interval.to_indices(coords)
                low, up = sorted((int(low), int(up)))
                low = max(0, min(int(coords.size) - 1, low))
                up = max(0, min(int(coords.size) - 1, up))
                mid = int(np.clip(nearest_index(coords, new_interval.center), low, up))
            else:
                low = up = mid = 0
            state = copy.deepcopy(new_interval.as_dict())
            state["axis_key"] = _role
            state["minimum"] = float(_space.minimum)
            state["maximum"] = float(_space.maximum)
            updates = {"axis_interval": state}
            if _source_kind in ("axis_integral", "axis_integral_crop"):
                updates.update(
                    {
                        "integral_low": int(low),
                        "integral_up": int(up),
                        "integral_mid": int(mid),
                    }
                )
            else:
                updates.update(
                    {
                        "slice_index": int(mid),
                        "integral_low": int(low),
                        "integral_up": int(up),
                    }
                )
            return updates

        return IntervalBinding(
            kind=INTERVAL_KIND_AXIS,
            space=space,
            interval=interval,
            editable=True,
            write=write,
        )

    def interval_binding(self, page: Any, axes: Any, *, kind: str) -> Optional[IntervalBinding]:
        params = page_params(page)
        if kind == INTERVAL_KIND_TIME:
            space = intervals.time_space_from_axes(axes)
            if space is None:
                return None
            source_params = params.get("source_params")
            source_params = source_params if isinstance(source_params, Mapping) else None
            interval = intervals.read_time_interval(
                params, space, fallback_params=source_params
            )
            # 历史页也能读取原快照，提交区间时若缺少来源会报告具体错误。
            return intervals.make_time_binding(kind, space, interval, editable=True)
        if kind == INTERVAL_KIND_AXIS:
            return self._axis_interval_binding(page, axes, params)
        return None

    @staticmethod
    def _volume_snapshot(page, params, info):
        derivative_axis = str(info.get("derivative_axis") or "E")

        def _axis_label(label: Any, unit: Any) -> str:
            return axis_label_text(type("_A", (), {"label": label, "unit": unit})())

        base_meta = {
            "derivative_axis": derivative_axis,
            "threshold": float(info["threshold"]),
            "xlabel": _axis_label(info["x_label"], info["x_unit"]),
            "ylabel": _axis_label(info["y_label"], info["y_unit"]),
            "zlabel": _axis_label(info["e_label"], info["e_unit"]),
            "x_unit": info["x_unit"],
            "y_unit": info["y_unit"],
            "e_unit": info["e_unit"],
        }
        if "page_denoise_applied_id" in info:
            base_meta["page_denoise_applied_id"] = info["page_denoise_applied_id"]
        if "denoise_execution" in info:
            base_meta["denoise_execution"] = copy.deepcopy(info["denoise_execution"])
        metadata = build_display_metadata(params, base=base_meta)
        x_axis = common.make_axis_spec(
            "X", info["coords"]["X"], label=info["x_label"], unit=info["x_unit"]
        )
        y_axis = common.make_axis_spec(
            "Y", info["coords"]["Y"], label=info["y_label"], unit=info["y_unit"]
        )
        e_axis = common.make_axis_spec(
            "E", info["coords"]["E"], label=info["e_label"], unit=info["e_unit"]
        )
        return DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT,
            kind=DataKind.VOLUME_3D,
            source_id=str(getattr(page, "source_id", "") or ""),
            array=np.ascontiguousarray(np.asarray(info["data"], dtype=np.float64)),
            axes=(x_axis, y_axis, e_axis),
            data_generation=0,
            page_id=str(getattr(page, "page_id", "") or "") or None,
            rotation_deg=float(params.get("source_rotation_angle", 0.0) or 0.0),
            metadata=metadata,
        )

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        info = self._denoised_derivative_info(page, self.derivative_context(page, data, cancel))
        derivative_axis = str(info.get("derivative_axis") or "E")
        if str(info.get("view") or "") == "3d":
            params = page_params(page)

            return self._volume_snapshot(page, params, info)
        base_meta = {
            "derivative_axis": derivative_axis,
            "threshold": float(info["threshold"]),
            "xlabel": axis_label_text(
                type("_A", (), {"label": info["x_label"], "unit": info["x_unit"]})()
            ),
            "ylabel": axis_label_text(
                type("_A", (), {"label": info["y_label"], "unit": info["y_unit"]})()
            ),
            "x_unit": info["x_unit"],
            "y_unit": info["y_unit"],
            "value_label": "Second derivative",
            "value_unit": "",
        }
        if "page_denoise_applied_id" in info:
            base_meta["page_denoise_applied_id"] = info["page_denoise_applied_id"]
        if "denoise_execution" in info:
            base_meta["denoise_execution"] = copy.deepcopy(info["denoise_execution"])
        horizontal = (info.get("plot_axes") or {}).get("x_key") or "X"
        base_meta["source_plot_axes"] = {"x_key": horizontal, "y_key": "E"}
        if horizontal == "K":
            base_meta.update(info.get("path_metadata") or {})
            if base_meta.get("path_show_guides"):
                base_meta["x_axis_guides"] = base_meta.get("path_node_k", [])
        # 裁剪模型使用 X/Y/E 的三轴格点。路径距离仅在内部映射到 X。
        grid_key = "Y" if horizontal == "Y" else "X"
        return contexts.render_map_from_context(
            page,
            info["data_xy"],
            coords={
                grid_key: np.asarray(info["x_values"], dtype=np.float64),
                "E": np.asarray(info["y_values"], dtype=np.float64),
            },
            x_key=grid_key,
            y_key="E",
            x_label=info["x_label"],
            x_unit=info["x_unit"],
            y_label=info["y_label"],
            y_unit=info["y_unit"],
            x_role=horizontal,
            y_role="E",
            source_id=str(getattr(page, "source_id", "") or ""),
            data_generation=0,
            base_metadata=base_meta,
            rotation_angle=0.0,
        )

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        return _CompanionController(view_id, page)

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return copy.deepcopy(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {})) if isinstance(payload, Mapping) else {}

    def export_formats_for(self, page: Any) -> Tuple[str, ...]:
        return tuple(self.export_formats)

    def export_dialog_info(self, page: Any, data: Any = None) -> Dict[str, Any]:
        params = page_params(page)
        source_view = str(params.get("source_view") or "")
        frozen = params.get("derivative_snapshot")
        if source_view == "3d" or (isinstance(frozen, Mapping) and str(frozen.get("view") or "") == "3d"):
            axis = str(params.get("derivative_axis") or "E")
            return {
                "title": "Save 3D second-derivative result",
                "default_name": f"second_derivative_3d_{axis}.mat",
                "allow_tabular": False,
            }
        return {
            "title": "Save second-derivative result",
            "default_name": "second_derivative.mat",
            "allow_tabular": True,
        }

    def publication_snapshot(self, page: Any, data: Any = None):
        if page_params(page).get("source_page_kind") == "builtin:path_slice":
            # 交由导出服务从 K–E 渲染模型冻结路径标记及分段信息。
            return None
        snapshot = self.compute_render_model(page, data, None)
        return exporting.build_2d_publication_snapshot(page, snapshot, data)

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        fmt = str(format_id or "").strip().lower()
        if fmt not in self.export_formats:
            raise ContractError(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"{self.page_kind} 不支持导出格式：{format_id!r}",
            )
        info = self._denoised_derivative_info(page, self.derivative_context(page, data, None))
        is_3d = str(info.get("view") or "") == "3d"
        if is_3d and fmt in exporting.FIGURE_FORMATS:
            raise ContractError(
                ErrorCode.UNSUPPORTED_FORMAT,
                "三维二阶导结果暂不支持图片导出。",
            )
        if fmt in exporting.FIGURE_FORMATS:
            x_label = str(info["x_label"] or "")
            if info["x_unit"]:
                x_label = f"{x_label} ({info['x_unit']})"
            y_label = str(info["y_label"] or "")
            if info["y_unit"]:
                y_label = f"{y_label} ({info['y_unit']})"
            figure_context = {
                "x": np.asarray(info["x_values"], dtype=np.float64),
                "y": np.asarray(info["y_values"], dtype=np.float64),
                "data": np.asarray(info["data_xy"], dtype=np.float64),
                "path_metadata": info.get("path_metadata"),
                "xlabel": x_label,
                "ylabel": y_label,
                "value_label": "Second derivative",
                "auto_value_label": True,
                "value_unit": "",
            }
            data_bytes = exporting.render_map_figure_bytes(figure_context, fmt)
            return exporting.figure_export_payload(
                data_bytes, page, fmt, fallback="second_derivative"
            )
        if not is_3d:
            plot_axes = dict(info.get("plot_axes") or {})
            if not plot_axes:
                label = str(info.get("x_label") or "").lower()
                role = "X" if "kx" in label else "Y"
                plot_axes = {"x_key": role, "y_key": "E"}
            info = dict(info, plot_axes=plot_axes)
        _title, default_name, payload = exporting.build_second_derivative_export_data(
            page, info, data
        )
        if is_3d:
            payload.update(
                {
                    "xlabel": f"{info['x_label']} ({info['x_unit']})" if info["x_unit"] else info["x_label"],
                    "ylabel": f"{info['y_label']} ({info['y_unit']})" if info["y_unit"] else info["y_label"],
                    "zlabel": f"{info['e_label']} ({info['e_unit']})" if info["e_unit"] else info["e_label"],
                    "x_unit": info["x_unit"],
                    "y_unit": info["y_unit"],
                    "e_unit": info["e_unit"],
                    "value_label": "Second derivative",
                    "value_unit": "",
                }
            )
        else:
            payload.update(
                {
                    "xlabel": f"{info['x_label']} ({info['x_unit']})" if info["x_unit"] else info["x_label"],
                    "ylabel": f"{info['y_label']} ({info['y_unit']})" if info["y_unit"] else info["y_label"],
                    "x_unit": info["x_unit"],
                    "y_unit": info["y_unit"],
                    "value_label": "Second derivative",
                    "value_unit": "",
                }
            )
        return exporting.encode_export_payload(
            payload,
            format_id=fmt,
            suggested_filename=exporting.export_suggested_filename(default_name, fmt),
        )


class GenericMap2DProvider:
    page_kind = PAGE_KIND_GENERIC_MAP2D
    display_name = "通用二维结果"
    requires_source = False
    can_duplicate = True
    surface_kind = "2d"
    export_formats = SUPPORTED_FORMATS_2D
    _ctx: Any = None

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {})) if isinstance(init_args, Mapping) else {}
        if normalize_map(params) is None:
            raise ValueError("通用二维结果页缺少有效的二维快照（map）。")
        return params

    def interval_binding(self, page: Any, axes: Any, *, kind: str) -> Optional[IntervalBinding]:
        if kind != INTERVAL_KIND_TIME:
            return None
        space = intervals.time_space_from_axes(axes)
        if space is None:
            return None
        params = page_params(page)
        fallback = params.get("source_params")
        fallback = fallback if isinstance(fallback, Mapping) else None
        interval = intervals.read_time_interval(params, space, fallback_params=fallback)
        # 通用二维结果页没有逐点选区/算法冻结来源，时间轴只读展示。
        return intervals.make_time_binding(kind, space, interval, editable=False)

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        params = page_params(page)
        snapshot = normalize_map(params)
        if snapshot is None:
            raise ValueError("通用二维结果页缺少有效的二维快照（map）。")
        x_values = np.asarray(snapshot["x"], dtype=np.float64)
        y_values = np.asarray(snapshot["y"], dtype=np.float64)
        data_xy = np.asarray(snapshot["data"], dtype=np.float64)
        base_meta = {
            "xlabel": snapshot["xlabel"],
            "ylabel": snapshot["ylabel"],
            "value_label": snapshot["value_label"],
            "value_unit": snapshot["value_unit"],
            "x_unit": snapshot["x_unit"],
            "y_unit": snapshot["y_unit"],
            "plugin_analysis": copy.deepcopy(params.get("plugin_analysis") or {}),
        }
        if self._ctx is not None:
            pid = str(getattr(page, "page_id", "") or "")
            if pid:
                try:
                    pipeline = self._ctx.get_service("builtin.denoise.pipeline", required=False)
                    apply_fn = getattr(pipeline, "apply_page_transform", None)
                    if callable(apply_fn):
                        arr2 = np.ascontiguousarray(data_xy.T, dtype=np.float32)
                        probe = DataSnapshot(
                            scope=DataScope.DISPLAYED_CURRENT,
                            kind=DataKind.MAP_2D,
                            source_id=str(getattr(page, "source_id", "") or ""),
                            array=arr2,
                            axes=(
                                common.make_axis_spec("X", x_values),
                                common.make_axis_spec("Y", y_values),
                            ),
                            data_generation=0,
                            page_id=pid,
                        )
                        transformed = apply_fn(pid, probe)
                        if isinstance(transformed, DataSnapshot) and transformed.array.shape == arr2.shape:
                            data_xy = np.ascontiguousarray(np.asarray(transformed.array, dtype=np.float64).T)
                            t_meta = getattr(transformed, "metadata", None)
                            if isinstance(t_meta, Mapping) and "page_denoise_applied_id" in t_meta:
                                base_meta["page_denoise_applied_id"] = t_meta["page_denoise_applied_id"]
                                if "denoise_execution" in t_meta:
                                    base_meta["denoise_execution"] = copy.deepcopy(t_meta["denoise_execution"])
                except Exception:
                    pass
        return contexts.render_map_from_context(
            page,
            data_xy,
            coords={
                "X": x_values,
                "Y": y_values,
                "E": np.arange(1, dtype=np.float64),
            },
            x_key="X",
            y_key="Y",
            x_label=snapshot["xlabel"],
            x_unit=snapshot["x_unit"],
            y_label=snapshot["ylabel"],
            y_unit=snapshot["y_unit"],
            x_role="X",
            y_role="Y",
            source_id=str(getattr(page, "source_id", "") or ""),
            data_generation=0,
            base_metadata=base_meta,
            rotation_angle=0.0,
        )

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any):
        return _CompanionController(view_id, page)

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        return copy.deepcopy(page_params(page))

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return copy.deepcopy(dict(payload or {})) if isinstance(payload, Mapping) else {}

    def export_formats_for(self, page: Any) -> Tuple[str, ...]:
        return tuple(self.export_formats)

    def export_dialog_info(self, page: Any, data: Any = None) -> Dict[str, Any]:
        return {
            "title": "导出二维结果",
            "default_name": exporting.safe_filename(
                getattr(page, "title", "") or "generic_map2d", "generic_map2d"
            ) + ".mat",
            "allow_tabular": True,
        }

    def publication_snapshot(self, page: Any, data: Any = None):
        snapshot = self.compute_render_model(page, data, None)
        return exporting.build_2d_publication_snapshot(page, snapshot, data)

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        fmt = str(format_id or "").strip().lower()
        if fmt not in self.export_formats:
            raise ContractError(
                ErrorCode.UNSUPPORTED_FORMAT,
                f"{self.page_kind} 不支持导出格式：{format_id!r}",
            )
        context = contexts.build_generic_map_context(page)
        if fmt in exporting.FIGURE_FORMATS:
            data_bytes = exporting.render_map_figure_bytes(context, fmt)
            return exporting.figure_export_payload(
                data_bytes, page, fmt, fallback="generic_map2d"
            )
        payload, _ = exporting.map_data_payload_from_snapshot(context)
        payload.update(exporting.scope_metadata_for_page(page))
        default_name = exporting.safe_filename(
            getattr(page, "title", "") or "generic_map2d", "generic_map2d"
        ) + ".mat"
        return exporting.encode_export_payload(
            payload,
            format_id=fmt,
            suggested_filename=exporting.export_suggested_filename(default_name, fmt),
        )


PROVIDERS = (
    EdcCurveProvider(),
    SliceDosProvider(),
    EnergyDosProvider(),
    SecondDerivativeProvider(),
    CurveComparisonProvider(),
    LogCurveProvider(),
    GenericCurveProvider(),
    GenericCurvesProvider(),
    GenericMap2DProvider(),
)


__all__ = [
    "CurveComparisonProvider",
    "CurvesViewController",
    "EdcCurveProvider",
    "EnergyDosProvider",
    "GenericCurveProvider",
    "GenericCurvesProvider",
    "GenericMap2DProvider",
    "LogCurveProvider",
    "PROVIDERS",
    "SecondDerivativeProvider",
    "SliceDosProvider",
]
