# -*- coding: utf-8 -*-
"""1D 曲线结果页的规范模型：画面、出版图与数据文件三路出口共用同一份取值。

零 Qt、零主窗口依赖。屏幕画布、出版快照与数值导出都从这里取坐标、标签、翻转
方向与逐点数值，不再各自推断规则。

不变式：数值导出写 x_raw / y_raw（保持原始坐标排列，不因 E 翻转重排）；屏幕与
出版图绘制 ascending_xy(x_raw, y_raw) 并通过轴限反转呈现 flip_x。任一有限采样点
(x_i, y_i) 在三路中逐点一一对应，极值范围与 NaN 位置一致。
"""
from __future__ import annotations

import copy
import re
from dataclasses import dataclass, field
from typing import Any, Dict, Mapping, Optional, Tuple

import numpy as np

from bandscope.core.axis_units import axis_label

#: 首期覆盖的 1D 曲线结果页型。
CURVE_1D_PAGE_KINDS = frozenset(
    {
        "edc_curve",
        "curve_comparison_1d",
        "log_curve",
        "energy_dos",
        "slice_dos",
        "plugin_curve",
        "plugin_curves",
    }
)

#: 源曲线语义 → 横轴键（log_curve 与比较页经变换后仍保留源语义）。
SOURCE_KIND_AXIS_KEYS = {
    "edc_curve": "E",
    "energy_dos": "E",
    "slice_dos": "delay",
}

#: 横轴键 → 数值导出主坐标键。
_AXIS_EXPORT_KEYS = {"E": "E", "delay": "time", "X": "kx", "Y": "ky"}

#: 逐曲线冻结元数据：键名与既有导出保持一致。
CURVE_METADATA_KEYS = (
    "index_bounds",
    "crop_rect",
    "kx_range",
    "ky_range",
    "energy_range",
    "source_t_index",
    "source_t_value",
    "source_t_indices",
    "source_t_range",
)

#: 整数索引元数据保持 int32；坐标、强度与其它浮点元数据统一 float64。
_INT_METADATA_KEYS = frozenset(
    {"index_bounds", "source_t_indices", "source_t_index", "scan_indices"}
)

#: 导出布局。
LAYOUT_SINGLE = "single"
LAYOUT_INDEXED = "indexed"
#: 通用曲线组：共用一条横坐标，每条曲线一列（与多选区 EDC 的索引布局无关）。
LAYOUT_CURVES = "curves"
LAYOUT_UNSUPPORTED = "unsupported"

_DEFAULT_EXPORT_TITLES = {
    "edc_curve": ("Save EDC curve result", "edc_curve.mat"),
    "curve_comparison_1d": ("Save EDC comparison result", "curve_comparison_1d.mat"),
    "log_curve": ("Save EDC log curve result", "log_curve.mat"),
    "energy_dos": ("Save Energy-DOS result", "energy_dos.mat"),
    "slice_dos": ("Save slice-integrated intensity", "slice_dos.mat"),
    "plugin_curve": ("导出分析结果", "plugin_curve.mat"),
    "plugin_curves": ("导出曲线组结果", "plugin_curves.mat"),
}

_ENERGY_LABEL_RE = re.compile(r"^e(\s*\(.*\))?$")


# ---------------------------------------------------------------------------
# 值对象
# ---------------------------------------------------------------------------


@dataclass(frozen=True, eq=False)
class CurveSeries1D:
    """一条 1D 曲线：原始坐标排列只读，NaN 间隙原样保留。"""

    curve_id: str
    label: str
    source_title: str
    x_raw: np.ndarray
    y_raw: np.ndarray
    palette_slot: int = 0
    is_base: bool = False
    metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        x = np.array(self.x_raw, dtype=np.float64).ravel()
        y = np.array(self.y_raw, dtype=np.float64).ravel()
        if x.size != y.size:
            raise ValueError("1D 曲线的坐标与强度点数不一致。")
        x.setflags(write=False)
        y.setflags(write=False)
        object.__setattr__(self, "x_raw", x)
        object.__setattr__(self, "y_raw", y)
        object.__setattr__(self, "metadata", dict(self.metadata or {}))

    def summary(self) -> dict:
        return {
            "curve_id": self.curve_id,
            "label": self.label,
            "source_title": self.source_title,
            "palette_slot": int(self.palette_slot),
            "is_base": bool(self.is_base),
            "point_count": int(self.x_raw.size),
            "finite_count": int(
                np.count_nonzero(np.isfinite(self.x_raw) & np.isfinite(self.y_raw))
            ),
            "x_range": _finite_range(self.x_raw),
            "y_range": _finite_range(self.y_raw),
        }


@dataclass(frozen=True, eq=False)
class Result1DModel:
    """一个 1D 曲线结果页的唯一规范模型。"""

    page_id: str = ""
    page_kind: str = ""
    view: str = "1d"
    title: str = ""
    source_curve_kind: Optional[str] = None
    x_axis_key: Optional[str] = None
    x_export_key: str = "x"
    xlabel: str = ""
    ylabel: str = "Intensity (a.u.)"
    flip_x: bool = False
    curves: Tuple[CurveSeries1D, ...] = ()
    exportable_data: bool = True
    allow_tabular: bool = True
    export_layout: str = LAYOUT_SINGLE
    export_dialog_title: str = ""
    default_export_name: str = ""
    extra_metadata: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self):
        object.__setattr__(self, "curves", tuple(self.curves or ()))
        object.__setattr__(self, "extra_metadata", dict(self.extra_metadata or {}))

    def to_summary_dict(self) -> dict:
        """纯 JSON 可序列化摘要（不含逐点数组），可直接 json.dumps()。"""
        return {
            "page_id": self.page_id,
            "page_kind": self.page_kind,
            "view": self.view,
            "title": self.title,
            "source_curve_kind": self.source_curve_kind,
            "x_axis_key": self.x_axis_key,
            "x_export_key": self.x_export_key,
            "xlabel": self.xlabel,
            "ylabel": self.ylabel,
            "flip_x": bool(self.flip_x),
            "exportable_data": bool(self.exportable_data),
            "allow_tabular": bool(self.allow_tabular),
            "export_layout": self.export_layout,
            "curve_count": len(self.curves),
            "curves": [curve.summary() for curve in self.curves],
        }


# ---------------------------------------------------------------------------
# 唯一纯规则函数
# ---------------------------------------------------------------------------


def ascending_xy(x, y) -> Tuple[np.ndarray, np.ndarray]:
    """降序横轴按对翻转成升序；屏幕显示与出版图共用。"""
    x_values = np.asarray(x, dtype=np.float64).ravel()
    y_values = np.asarray(y, dtype=np.float64).ravel()
    if (
        x_values.size > 1
        and x_values.size == y_values.size
        and float(x_values[0]) > float(x_values[-1])
    ):
        x_values = np.flip(x_values, axis=0)
        y_values = np.flip(y_values, axis=0)
    return x_values, y_values


def resolve_1d_axis_key(context, *, spec=None) -> Optional[str]:
    """解析横轴键：显式标记 → 已知页型／源类型 → 横轴标签语义。"""
    if not isinstance(context, Mapping):
        return None
    explicit = context.get("x_axis_key")
    if explicit:
        return str(explicit)
    kind = _source_curve_kind(context, spec)
    if kind in SOURCE_KIND_AXIS_KEYS:
        return SOURCE_KIND_AXIS_KEYS[kind]
    return _axis_key_from_label(context.get("xlabel"))


def resolve_1d_xlabel(
    x_axis_key,
    raw_xlabel,
    *,
    coord_sources=None,
    coord_units=None,
    axis_assignment=None,
) -> str:
    """有坐标来源／单位元数据时诚实生成标签；缺元数据时回退原标签。"""
    raw = str(raw_xlabel or "")
    key = str(x_axis_key or "")
    if not key or not coord_sources:
        return raw
    sources = dict(coord_sources or {})
    units = dict(coord_units or {})
    source = str(sources.get(key, "index"))
    unit = units.get(key)
    if key == "delay" and axis_assignment is not None and getattr(
        axis_assignment, "has_scan", False
    ):
        name = getattr(axis_assignment, "display_scan_name", None)
        is_time = bool(getattr(axis_assignment, "is_time", False))
        return axis_label(
            "delay",
            source,
            unit,
            name=None if is_time and name == "时间" else name,
            use_time_default=is_time,
        )
    return axis_label(key, source, unit)


def resolve_1d_export_key(context, *, axis_assignment=None) -> str:
    """按上下文解析数值导出的主坐标键（"E" / "time" / "scan_coordinates" / 插件轴首词）。"""
    return _export_key(
        resolve_1d_axis_key(context),
        context.get("xlabel") if isinstance(context, Mapping) else "",
        axis_assignment,
    )


def should_flip_1d_x(x_axis_key, *, display_e_flip: bool) -> bool:
    """唯一翻转判据：只有能量轴随 E 翻转镜像显示。"""
    return bool(display_e_flip) and str(x_axis_key or "") == "E"


# ---------------------------------------------------------------------------
# 模型组装
# ---------------------------------------------------------------------------


def build_result_1d_model(
    spec,
    context,
    *,
    coord_sources=None,
    coord_units=None,
    axis_assignment=None,
    display_e_flip: bool = False,
    scope_metadata=None,
    time_metadata=None,
    export_extras=None,
    default_export_name=None,
    export_dialog_title=None,
) -> Result1DModel:
    """把宿主上下文收敛成唯一的 Result1DModel。"""
    if not isinstance(context, Mapping) or context.get("view") not in {
        "1d",
        "1d_comparison",
    }:
        raise ValueError("只有 1D 曲线结果页才能建立 Result1DModel。")

    view = str(context["view"])
    params = dict(getattr(spec, "params", None) or {})
    page_kind = _page_kind(spec, context)
    page_id = str(getattr(spec, "page_id", "") or context.get("page_id") or "")
    title = str(context.get("title") or getattr(spec, "title", "") or "")
    source_kind = _source_curve_kind(context, spec)
    x_axis_key = resolve_1d_axis_key(context, spec=spec)
    if context.get("declared_axis_labels"):
        # 冻结快照页自己声明轴名：不按当前数据源的坐标元数据改写。
        xlabel = str(context.get("xlabel") or "")
    else:
        xlabel = resolve_1d_xlabel(
            x_axis_key,
            context.get("xlabel", ""),
            coord_sources=coord_sources,
            coord_units=coord_units,
            axis_assignment=axis_assignment,
        )
    ylabel = str(context.get("ylabel") or "Intensity (a.u.)")
    flip_x = should_flip_1d_x(x_axis_key, display_e_flip=display_e_flip)

    metadata_by_id = _metadata_by_id(context, params)
    single = view == "1d"
    curves = tuple(
        _curve_series(
            curve,
            index,
            metadata_by_id=metadata_by_id,
            title=title,
            single=single,
        )
        for index, curve in enumerate(_context_curves(context))
    )

    layout = _export_layout(page_kind, source_kind, params, context, curves)
    exportable = layout != LAYOUT_UNSUPPORTED
    tabular = layout in {LAYOUT_SINGLE, LAYOUT_CURVES}
    dialog_title, default_name = _DEFAULT_EXPORT_TITLES.get(
        page_kind, ("导出 1D 曲线结果", f"{page_kind or 'result_1d'}.mat")
    )

    extra: Dict[str, Any] = {}
    rotation = params.get("source_rotation_angle")
    if rotation is None:
        rotation = context.get("source_rotation_angle")
    if rotation is not None:
        extra["source_rotation_angle"] = float(rotation)
    for key, context_key in (
        ("crop_range", "crop_bounds"),
        ("erase_range", "erase_bounds"),
    ):
        if context.get(context_key) is not None:
            extra[key] = np.asarray(context[context_key], dtype=np.float64).reshape(-1)
    scope = (
        scope_metadata
        if scope_metadata is not None
        else params.get("source_scope_metadata")
    )
    if scope:
        extra["source_scope_metadata"] = copy.deepcopy(dict(scope))
    if time_metadata:
        extra["time_metadata"] = dict(time_metadata)
    if export_extras:
        extra["export_extras"] = dict(export_extras)

    return Result1DModel(
        page_id=page_id,
        page_kind=page_kind,
        view=view,
        title=title,
        source_curve_kind=source_kind,
        x_axis_key=x_axis_key,
        x_export_key=_export_key(x_axis_key, context.get("xlabel"), axis_assignment),
        xlabel=xlabel,
        ylabel=ylabel,
        flip_x=flip_x,
        curves=curves,
        exportable_data=exportable,
        allow_tabular=tabular,
        export_layout=layout,
        export_dialog_title=str(export_dialog_title or dialog_title),
        default_export_name=str(default_export_name or default_name),
        extra_metadata=extra,
    )


def build_1d_data_export_payload(model: Result1DModel) -> Tuple[dict, Optional[str]]:
    """返回 (export_data, primary_x_key)；数值按原始坐标排列写入。"""
    if not model.exportable_data or model.export_layout == LAYOUT_UNSUPPORTED:
        raise ValueError("该 1D 结果页不支持数据导出。")

    export_data: Dict[str, Any] = {}
    primary_x_key: Optional[str] = None
    if model.export_layout == LAYOUT_SINGLE:
        curve = model.curves[0]
        primary_x_key = model.x_export_key
        export_data[primary_x_key] = np.array(curve.x_raw, dtype=np.float64, copy=True)
        export_data["intensity"] = np.array(curve.y_raw, dtype=np.float64, copy=True)
        _write_curve_metadata(export_data, curve.metadata, "")
    elif model.export_layout == LAYOUT_CURVES:
        # 首列横坐标，其余每条曲线一列；原始排列与 NaN 原样写出。
        primary_x_key = model.x_export_key
        export_data[primary_x_key] = np.array(
            model.curves[0].x_raw, dtype=np.float64, copy=True
        )
        export_data["curves"] = np.vstack(
            [np.array(curve.y_raw, dtype=np.float64, copy=True) for curve in model.curves]
        )
        export_data["curve_labels"] = np.asarray(
            [str(curve.label) for curve in model.curves]
        )
        for index, curve in enumerate(model.curves, 1):
            _write_curve_metadata(export_data, curve.metadata, f"_{index}")
    else:
        for index, curve in enumerate(model.curves, 1):
            export_data[f"{model.x_export_key}_{index}"] = np.array(
                curve.x_raw, dtype=np.float64, copy=True
            )
            export_data[f"intensity_{index}"] = np.array(
                curve.y_raw, dtype=np.float64, copy=True
            )
            _write_curve_metadata(export_data, curve.metadata, f"_{index}")

    extra = model.extra_metadata
    if extra.get("source_rotation_angle") is not None:
        export_data["source_rotation_angle"] = np.asarray(
            [float(extra["source_rotation_angle"])], dtype=np.float64
        )
    for key in ("crop_range", "erase_range"):
        if extra.get(key) is not None:
            export_data[key] = np.asarray(extra[key], dtype=np.float64).reshape(-1)
    for key, value in (extra.get("source_scope_metadata") or {}).items():
        export_data[key] = value
    for key, value in (extra.get("time_metadata") or {}).items():
        export_data.setdefault(key, value)
    for key, value in (extra.get("export_extras") or {}).items():
        export_data[key] = value
    return export_data, primary_x_key


def build_1d_publication_payload(model: Result1DModel) -> dict:
    """直接产出 PublicationSnapshot.payload；曲线统一升序，翻转只改轴方向。"""
    curves = []
    for index, curve in enumerate(model.curves):
        x, y = ascending_xy(curve.x_raw, curve.y_raw)
        if x.size == 0:
            continue
        curves.append(
            {
                "x": x,
                "y": y,
                "label": curve.label or None,
                "curve_id": curve.curve_id or f"legacy:{index}",
                "source_title": curve.source_title,
                "is_base": bool(curve.is_base),
                "palette_slot": int(curve.palette_slot),
            }
        )
    flip_axis = "x" if model.flip_x else None
    if model.view == "1d":
        if not curves or not np.any(np.isfinite(curves[0]["y"])):
            raise ValueError("曲线数据为空或全部无效，不能生成图片。")
        return {
            "curve": curves[0],
            "title": model.title,
            "xlabel": model.xlabel,
            "ylabel": model.ylabel,
            "flip_axis": flip_axis,
        }
    if not curves:
        raise ValueError("比较页没有可导出的曲线。")
    for index, curve in enumerate(curves):
        curve["label"] = curve["label"] or f"Curve {index + 1}"
    return {
        "curves": curves,
        "title": model.title,
        "xlabel": model.xlabel,
        "ylabel": model.ylabel,
        "comparison_kind": model.source_curve_kind or model.page_kind or None,
        "flip_axis": flip_axis,
    }


# ---------------------------------------------------------------------------
# 内部辅助
# ---------------------------------------------------------------------------


def _finite_range(values):
    array = np.asarray(values, dtype=np.float64)
    finite = array[np.isfinite(array)]
    if not finite.size:
        return None
    return [float(finite.min()), float(finite.max())]


def _page_kind(spec, context) -> str:
    kind = getattr(spec, "page_kind", None)
    if kind:
        return str(kind)
    return str(context.get("page_kind") or "")


def _source_curve_kind(context, spec=None) -> Optional[str]:
    params = getattr(spec, "params", None) or {}
    for candidate in (
        context.get("source_curve_kind"),
        params.get("source_curve_kind"),
    ):
        if candidate:
            return str(candidate)
    page_kind = _page_kind(spec, context)
    if page_kind in SOURCE_KIND_AXIS_KEYS:
        return page_kind
    for candidate in (
        context.get("comparison_kind"),
        params.get("comparison_kind"),
    ):
        if candidate in SOURCE_KIND_AXIS_KEYS:
            return str(candidate)
    for curve in _context_curves(context):
        if isinstance(curve, Mapping) and curve.get("curve_kind") in SOURCE_KIND_AXIS_KEYS:
            return str(curve["curve_kind"])
    return None


def _axis_key_from_label(xlabel) -> Optional[str]:
    text = str(xlabel or "").strip().lower()
    if not text:
        return None
    if "energy" in text or _ENERGY_LABEL_RE.match(text):
        return "E"
    if "delay" in text or "time" in text:
        return "delay"
    if "kx" in text:
        return "X"
    if "ky" in text:
        return "Y"
    return None


def _export_key(x_axis_key, raw_xlabel, axis_assignment=None) -> str:
    key = str(x_axis_key or "")
    if key == "delay":
        if (
            axis_assignment is not None
            and getattr(axis_assignment, "has_scan", False)
            and not getattr(axis_assignment, "is_time", True)
        ):
            return "scan_coordinates"
        return "time"
    if key in _AXIS_EXPORT_KEYS:
        return _AXIS_EXPORT_KEYS[key]
    return str(raw_xlabel or "").split(" ")[0].strip() or "x"


def _context_curves(context):
    if context.get("view") == "1d":
        return [context]
    return list(context.get("curves") or ())


def _metadata_by_id(context, params) -> dict:
    items = context.get("curve_metadata")
    if items is None:
        items = params.get("curve_metadata")
    return {
        str(item.get("curve_id")): item
        for item in (items or ())
        if isinstance(item, Mapping) and item.get("curve_id") is not None
    }


def _curve_metadata(context, curve, metadata_by_id, *, single) -> dict:
    metadata: Dict[str, Any] = {}
    if single:
        for key in CURVE_METADATA_KEYS:
            if context.get(key) is not None:
                metadata[key] = context[key]
    item = metadata_by_id.get(str(curve.get("curve_id") or ""))
    if isinstance(item, Mapping):
        for key in CURVE_METADATA_KEYS:
            if item.get(key) is not None:
                metadata[key] = item[key]
    return metadata


def _curve_series(curve, index, *, metadata_by_id, title, single) -> CurveSeries1D:
    if not isinstance(curve, Mapping):
        raise ValueError("1D 曲线条目必须是映射。")
    curve_id = str(curve.get("curve_id") or ("main" if single else f"legacy:{index}"))
    source_title = str(curve.get("source_title") or title)
    if single:
        label = str(curve.get("label") or "")
    else:
        label = str(
            curve.get("label") or curve.get("source_title") or f"Curve {index + 1}"
        )
    try:
        palette_slot = int(curve.get("palette_slot", index))
    except (TypeError, ValueError):
        palette_slot = index
    return CurveSeries1D(
        curve_id=curve_id,
        label=label,
        source_title=source_title,
        x_raw=np.asarray(curve.get("x_data"), dtype=np.float64).ravel(),
        y_raw=np.asarray(curve.get("y_data"), dtype=np.float64).ravel(),
        palette_slot=palette_slot,
        is_base=bool(curve.get("is_base", index == 0)),
        metadata=_curve_metadata(curve, curve, metadata_by_id, single=single),
    )


def _export_layout(page_kind, source_kind, params, context, curves) -> str:
    if not curves:
        return LAYOUT_UNSUPPORTED
    if page_kind == "plugin_curves" or source_kind == "plugin_curves":
        # 通用曲线组走自己的布局：共用一条横坐标，每条曲线一列。
        # 多选区 EDC 的索引布局（E_i / intensity_i）不适用于这里。
        return LAYOUT_CURVES if _shared_x(curves) else LAYOUT_UNSUPPORTED
    policy = str(
        context.get("x_match_policy") or params.get("x_match_policy") or "shared"
    )
    # EDC 冻结曲线族保持既有 E_i / intensity_i 索引布局（单条 EDC 取对数后也是）。
    if source_kind == "edc_curve" and (
        page_kind == "log_curve"
        or (page_kind == "curve_comparison_1d" and policy == "per_curve")
    ):
        return LAYOUT_INDEXED
    if str(context.get("view")) == "1d":
        return LAYOUT_SINGLE
    if page_kind == "log_curve" and len(curves) == 1:
        return LAYOUT_SINGLE
    return LAYOUT_UNSUPPORTED


def _shared_x(curves) -> bool:
    """曲线组共用同一条横坐标：逐点完全相等才允许按列导出。"""
    first = np.asarray(curves[0].x_raw, dtype=np.float64)
    return all(
        np.array_equal(np.asarray(curve.x_raw, dtype=np.float64), first)
        for curve in curves
    )


def _metadata_array(key, value):
    if key == "crop_rect":
        if not isinstance(value, Mapping):
            return None
        try:
            return np.asarray(
                [
                    int(value["x_low"]),
                    int(value["x_up"]),
                    int(value["y_low"]),
                    int(value["y_up"]),
                ],
                dtype=np.int32,
            )
        except (KeyError, TypeError, ValueError):
            return None
    dtype = np.int32 if key in _INT_METADATA_KEYS else np.float64
    try:
        return np.asarray(value, dtype=dtype).reshape(-1)
    except (TypeError, ValueError):
        return None


def _write_curve_metadata(export_data, metadata, suffix) -> None:
    for key in CURVE_METADATA_KEYS:
        value = (metadata or {}).get(key)
        if value is None:
            continue
        array = _metadata_array(key, value)
        if array is not None:
            export_data[key + suffix] = array
