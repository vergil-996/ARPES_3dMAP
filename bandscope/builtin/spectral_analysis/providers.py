# -*- coding: utf-8 -*-
"""builtin.spectral_analysis 页型提供者（PageTypeProvider 实现）与视图控制器。"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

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

from . import common, contexts, exporting, intervals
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


def _apply_denoise_for_page(ctx: Any, page: Any, payload: Any) -> Any:
    if ctx is None or page is None or payload is None:
        return payload
    pid = str(getattr(page, "page_id", "") or "")
    if not pid:
        return payload
    try:
        pipeline = ctx.get_service("builtin.denoise.pipeline", required=False)
        fn = getattr(pipeline, "apply_page_transform", None)
        if callable(fn):
            return fn(pid, payload)
    except Exception:
        pass
    return payload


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
        return _apply_denoise_for_page(self._ctx, page, context)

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
            x_unit="",
            y_label=str(context.get("ylabel") or "Intensity (a.u.)"),
            y_unit="",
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
        return contexts.build_edc_context(page, data, cancel)


class SliceDosProvider(_OneDimensionalPageProvider):
    page_kind = PAGE_KIND_SLICE_DOS
    display_name = "切片内强度积分"

    def _build_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        return contexts.build_slice_dos_context(page, data, cancel)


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
        return contexts.build_energy_dos_context(page, data, cancel)


class GenericCurveProvider(_OneDimensionalPageProvider):
    page_kind = PAGE_KIND_GENERIC_CURVE
    display_name = "通用曲线结果"
    requires_source = False
    supports_time_binding = True

    def _time_binding_editable(self, page: Any, params: Mapping[str, Any]) -> bool:
        return intervals.edc_recomputable(params)

    def _time_binding_fallback_params(self, page: Any, params: Mapping[str, Any]) -> Any:
        return _edc_fallback_params(page, params)

    def _validate_params(self, params: Mapping[str, Any]) -> None:
        if normalize_curve_snapshot(params.get("base_curve")) is None:
            raise ValueError("通用曲线结果页缺少有效的曲线快照（base_curve）。")

    def _build_context(self, page: Any, data: Any, cancel: Any) -> Dict[str, Any]:
        return contexts.build_generic_curve_context(page, data)


# ---------------------------------------------------------------------------
# 自定义交互页：多曲线（比较 / 对数 / 通用曲线组）
# ---------------------------------------------------------------------------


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

    def widget(self) -> Any:
        return getattr(self, "_widget", None)

    def _compute_context(self) -> Optional[Mapping[str, Any]]:
        try:
            context = self._context_builder(self._page, self._data_service, None)
        except Exception:
            return None
        if context is None or self._ctx is None:
            return context
        pid = str(getattr(self._page, "page_id", "") or "")
        if not pid:
            return context
        try:
            pipeline = self._ctx.get_service("builtin.denoise.pipeline", required=False)
            if pipeline is not None and hasattr(pipeline, "apply_page_transform"):
                return pipeline.apply_page_transform(pid, context)
        except Exception:
            pass
        return context

    def render(self) -> None:
        if self.disposed or getattr(self, "_axes", None) is None:
            return
        context = self._compute_context()
        axes = self._axes
        axes.clear()
        if not isinstance(context, Mapping):
            if getattr(self, "_canvas", None) is not None:
                self._canvas.draw_idle()
            return
        try:
            from bandscope.ui import theme

            axes.set_facecolor(theme.CANVAS_BG)
            text_color = theme.TEXT_1
            grid_color = theme.BORDER_HEX
        except Exception:
            axes.set_facecolor("#1b1d21")
            text_color = "#e6e6e6"
            grid_color = "#3a3d42"
        palette = ("#4FC3F7", "#FFB74D", "#81C784", "#BA68C8", "#F06292", "#FFD54F")
        params = page_params(self._page)
        flip = bool(params.get("e_flipped", False)) and str(context.get("x_axis_key") or "") == "E"
        curves = [context] if context.get("view") == "1d" else list(context.get("curves") or ())
        for index, curve in enumerate(curves):
            if not isinstance(curve, Mapping):
                continue
            x_values = np.asarray(curve.get("x_data"), dtype=np.float64).reshape(-1)
            y_values = np.asarray(curve.get("y_data"), dtype=np.float64).reshape(-1)
            if flip:
                finite = x_values[np.isfinite(x_values)]
                if finite.size:
                    x_values = (float(finite.min()) + float(finite.max())) - x_values
            axes.plot(
                x_values,
                y_values,
                color=palette[index % len(palette)],
                linewidth=1.6,
                label=str(curve.get("label") or ""),
            )
        axes.set_title(str(context.get("title") or getattr(self._page, "title", "") or ""), color=text_color, fontsize=10)
        axes.set_xlabel(str(context.get("xlabel") or ""), color=text_color)
        axes.set_ylabel(str(context.get("ylabel") or ""), color=text_color)
        axes.tick_params(colors=text_color, labelsize=8)
        axes.grid(True, color=grid_color, linewidth=0.5, alpha=0.35)
        for spine in axes.spines.values():
            spine.set_color(grid_color)
        if len(curves) > 1:
            axes.legend(fontsize=8, frameon=False, labelcolor=text_color)
        if getattr(self, "_canvas", None) is not None:
            self._canvas.draw_idle()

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
        return _apply_denoise_for_page(self._ctx, page, context)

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
        return contexts.build_curve_comparison_context(page, cancel, data=data)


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
        return contexts.build_log_curve_context(page, cancel, data=data)


class GenericCurvesProvider(_CurveCollectionProviderBase):
    page_kind = PAGE_KIND_GENERIC_CURVES
    display_name = "通用曲线组结果"
    requires_source = False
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
        return contexts.build_generic_curves_context(page)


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
                        common.make_axis_spec("X", out["x_values"]),
                        common.make_axis_spec("Y", out["y_values"]),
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
        if data is not None:
            from . import recompute

            try:
                recomputed = recompute.recompute_second_derivative_context(
                    page, params, data, cancel
                )
            except Exception:
                recomputed = None
            if recomputed is not None:
                return recomputed
        threshold = self._threshold(params)
        frozen = params.get("derivative_snapshot")
        if isinstance(frozen, Mapping) and frozen.get("data") is not None:
            if str(frozen.get("view") or "") == "3d":
                return self._frozen_3d_context(frozen, params, threshold)
            data_xy = np.asarray(frozen.get("data"), dtype=np.float64)
            x_values = np.asarray(frozen.get("x"), dtype=np.float64).reshape(-1)
            y_values = np.asarray(frozen.get("y"), dtype=np.float64).reshape(-1)
            if data_xy.ndim != 2 or data_xy.shape != (x_values.size, y_values.size):
                raise ValueError("冻结二阶导数据形状与坐标不一致。")
            return {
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
        try:
            if source_page_id:
                snapshot = data.capture_view_data(
                    page_id=str(source_page_id), scope="displayed_current"
                )
            else:
                snapshot = data.capture_view_data(scope="displayed_current")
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
        space = intervals.spatial_space_from_axes(axes, role)
        if space is None:
            return None
        source_params = params.get("source_params")
        source_params = source_params if isinstance(source_params, Mapping) else {}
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
            editable = bool(
                source_params is not None
                and intervals.canonical_source_kind(params.get("source_page_kind")) is not None
            )
            interval = intervals.read_time_interval(
                params, space, fallback_params=source_params
            )
            return intervals.make_time_binding(kind, space, interval, editable=editable)
        if kind == INTERVAL_KIND_AXIS:
            return self._axis_interval_binding(page, axes, params)
        return None

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        info = self._denoised_derivative_info(page, self.derivative_context(page, data, cancel))
        derivative_axis = str(info.get("derivative_axis") or "E")
        if str(info.get("view") or "") == "3d":
            params = page_params(page)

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
        return contexts.render_map_from_context(
            page,
            info["data_xy"],
            coords={
                "X": np.asarray(info["x_values"], dtype=np.float64),
                "Y": np.asarray(info["y_values"], dtype=np.float64),
                "E": np.arange(1, dtype=np.float64),
            },
            x_key="X",
            y_key="Y",
            x_label=info["x_label"],
            x_unit=info["x_unit"],
            y_label=info["y_label"],
            y_unit=info["y_unit"],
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
                "xlabel": x_label,
                "ylabel": y_label,
                "value_label": "Second derivative",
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
