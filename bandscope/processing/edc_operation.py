"""零 Qt 的选区 EDC 分析操作：来源掩膜、轴裁剪重放、逐框积分与结果契约。

本模块不导入 Qt，也不依赖主窗口：来源由调用方以 :class:`EdcPreparedSource` 传入，
这里只做与窗口无关的来源掩膜、轴裁剪重放、逐框积分与结果载荷组装。桌面入口与
程序调用共用同一条计算链路；失败一律抛 :class:`EdcOperationError`（稳定错误码 +
可读信息），不弹窗、不吞异常。
"""
from __future__ import annotations

import copy
import uuid
from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping, Optional, Sequence

import numpy as np

from bandscope.core.crop_model import (
    CropSelection,
    SPATIAL_KEYS,
    apply_selection,
    capture_selection_geometry,
    selection_grid_mask,
)
from bandscope.core.data_scope import (
    DataScopeDescriptor,
    ScopedSpatialArray,
    scoped_descriptor_from_array,
)
from bandscope.core.rotation_geometry import xy_canvas_mask
from bandscope.processing.edc import EdcCurveData, integrate_edc


#: 结果页参数里冻结来源快照的键。
EDC_SOURCE_KEY = "edc_source"

#: 2D 积分面来源页的页面类型。
AXIS_PAGE_KINDS = frozenset({"axis_integral", "axis_integral_crop"})

SOURCE_NOT_FOUND = "source_not_found"
SOURCE_CLOSING = "source_closing"
PAGE_NOT_FOUND = "page_not_found"
SOURCE_PAGE_MISMATCH = "source_page_mismatch"
UNSUPPORTED_PAGE_KIND = "unsupported_page_kind"
NO_SELECTIONS = "no_selections"
INVALID_SELECTION = "invalid_selection"
EMPTY_SOURCE = "empty_source"
NO_VALID_SAMPLES = "no_valid_samples"
SOURCE_UNAVAILABLE = "source_unavailable"

#: 全部稳定错误码；程序调用方按码分支，不解析文案。
EDC_ERROR_CODES = frozenset(
    {
        SOURCE_NOT_FOUND,
        SOURCE_CLOSING,
        PAGE_NOT_FOUND,
        SOURCE_PAGE_MISMATCH,
        UNSUPPORTED_PAGE_KIND,
        NO_SELECTIONS,
        INVALID_SELECTION,
        EMPTY_SOURCE,
        NO_VALID_SAMPLES,
        SOURCE_UNAVAILABLE,
    }
)


class EdcOperationError(ValueError):
    """选区 EDC 操作的失败：稳定错误码 + 可读信息。"""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = str(code)
        self.message = str(message)


# ------------------------------------------------------------------ 选区输入
@dataclass(frozen=True)
class EdcSelectionInput:
    """一个待积分的选区：页内编号、自定义名称（空串表示未改名）与几何。"""

    selection_id: str
    selection: CropSelection
    name: str = ""

    def __post_init__(self):
        object.__setattr__(self, "selection_id", str(self.selection_id))
        object.__setattr__(self, "name", str(self.name or "").strip())


def selection_snapshot(value) -> CropSelection:
    """把选区几何规范成独立的 :class:`CropSelection` 快照。"""
    if isinstance(value, CropSelection):
        return copy.deepcopy(value)
    if isinstance(value, Mapping):
        try:
            return CropSelection.from_dict(copy.deepcopy(dict(value)))
        except (KeyError, TypeError, ValueError) as exc:
            raise EdcOperationError(
                INVALID_SELECTION, f"EDC 选区无法解析：{exc}"
            ) from exc
    raise EdcOperationError(INVALID_SELECTION, "EDC 选区快照无效。")


def normalize_selection_input(value, *, index: int = 0) -> EdcSelectionInput:
    """把显式传入的选区规范成 :class:`EdcSelectionInput`。

    支持 :class:`EdcSelectionInput`、`CropSelection`、带 `selection`/`selection_id`/
    `name` 属性的条目（如 `SelectionBoxEntry`）以及它们的序列化字典。没有编号时按
    传入顺序编成 `"1"`、`"2"`……
    """
    if isinstance(value, EdcSelectionInput):
        return value
    fallback_id = str(index + 1)
    if isinstance(value, CropSelection):
        return EdcSelectionInput(fallback_id, selection_snapshot(value))
    if isinstance(value, Mapping):
        if "selection" in value:
            return EdcSelectionInput(
                value.get("selection_id", fallback_id),
                selection_snapshot(value.get("selection")),
                value.get("name", ""),
            )
        return EdcSelectionInput(
            value.get("selection_id", fallback_id),
            selection_snapshot(value),
            value.get("name", ""),
        )
    if hasattr(value, "selection") and hasattr(value, "selection_id"):
        return EdcSelectionInput(
            getattr(value, "selection_id", fallback_id),
            selection_snapshot(getattr(value, "selection", None)),
            getattr(value, "name", "") or "",
        )
    raise EdcOperationError(
        INVALID_SELECTION,
        "EDC 选区必须是 CropSelection、框选条目或它们的序列化字典。",
    )


def normalize_selection_inputs(values) -> tuple[EdcSelectionInput, ...]:
    """按传入顺序规范化一组选区。"""
    if values is None:
        return ()
    if isinstance(values, (EdcSelectionInput, CropSelection, Mapping)) or hasattr(
        values, "selection"
    ):
        values = (values,)
    return tuple(
        normalize_selection_input(value, index=index)
        for index, value in enumerate(values)
    )


# ------------------------------------------------------------------ 来源值对象
@dataclass(frozen=True)
class EdcPreparedSource:
    """已准备好的 EDC 来源：数据、坐标、掩膜与冻结快照，与窗口无关。"""

    data: Any
    coords: Mapping[str, Any]
    full_shape: tuple
    view: str
    data_bounds: tuple
    axis_index: Optional[int] = None
    normal_index_bounds: Optional[tuple] = None
    valid_mask: Any = None
    rotation_angle: float = 0.0
    source_page_id: str = ""
    source_page_kind: str = ""
    source_title: str = ""
    data_scope_id: str = "full"
    frozen_source: Mapping[str, Any] = field(default_factory=dict)
    source_scope_metadata: Mapping[str, Any] = field(default_factory=dict)
    time_metadata: Mapping[str, Any] = field(default_factory=dict)
    #: 来源的坐标来源／单位元数据；随结果页冻结，离线后仍用同一诚实轴标签。
    coord_sources: Mapping[str, str] = field(default_factory=dict)
    coord_units: Mapping[str, Any] = field(default_factory=dict)
    #: 调用方／页型提供者声明该来源允许作为选区 EDC 输入；None 按结构校验。
    edc_source_allowed: Optional[bool] = None


def full_shape_from_coords(coords) -> tuple[int, int, int]:
    """完整数据域的 [X, Y, E] 形状。"""
    try:
        return tuple(int(np.asarray(coords[key]).size) for key in ("X", "Y", "E"))
    except (KeyError, TypeError, ValueError) as exc:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源缺少 X/Y/E 坐标轴。") from exc


def _context_valid_mask(context):
    valid = context.get("spatial_valid_mask", context.get("valid_mask"))
    canvas = context.get("canvas_mask")
    if valid is None:
        return None if canvas is None else np.asarray(canvas, dtype=bool)
    valid = np.asarray(valid, dtype=bool)
    if canvas is not None:
        valid = valid & np.asarray(canvas, dtype=bool)
    return valid


def _source_domain_mask(context, raw_data, full_shape):
    bounds = context.get("source_data_bounds")
    if bounds is None:
        descriptor = scoped_descriptor_from_array(raw_data)
        if descriptor is None or descriptor.is_full:
            return None
        bounds = descriptor.spatial_bounds
    descriptor = DataScopeDescriptor(
        "edc-source-domain",
        tuple(full_shape) + (1,),
        tuple(bounds),
    )
    bounds = descriptor.spatial_bounds
    angle = float(context.get("rotation_angle", 0.0) or 0.0)
    xy = xy_canvas_mask(full_shape[:2], angle, source_bounds=bounds[:4])
    energy = np.zeros(full_shape[2], dtype=bool)
    energy_low, energy_up = bounds[4:]
    energy[energy_low:energy_up + 1] = True
    return xy[:, :, None] & energy[None, None, :]


def spatial_source_from_context(context, coords, raw_data):
    """从渲染上下文取出三维空间来源：`(数据, 完整形状, 数据域, 有效掩膜)`。"""
    source_data = context.get("data")
    valid_mask = _context_valid_mask(context)
    descriptor = scoped_descriptor_from_array(source_data)
    data_bounds = context.get("data_bounds")
    if descriptor is None and data_bounds is not None:
        full_shape = context.get("full_shape")
        if full_shape is None:
            raw_shape = getattr(raw_data, "shape", ())
            full_shape = (
                raw_shape[:3] if len(raw_shape) >= 3 else full_shape_from_coords(coords)
            )
        full_shape = tuple(int(size) for size in full_shape)
        delay = coords.get("delay")
        time_size = int(np.asarray(delay).size) if delay is not None else 1
        descriptor = DataScopeDescriptor(
            "edc-source",
            full_shape + (max(time_size, 1),),
            tuple(int(value) for value in data_bounds),
        )
        source_data = ScopedSpatialArray(np.asarray(source_data), descriptor)
    if descriptor is not None:
        return (
            source_data,
            descriptor.full_shape[:3],
            descriptor.spatial_bounds,
            valid_mask,
        )

    data = np.asarray(source_data)
    if data.ndim != 3:
        raise EdcOperationError(
            SOURCE_UNAVAILABLE, "EDC 来源必须是已完成时间缩减的三维空间数组。"
        )
    full_shape = tuple(int(size) for size in data.shape)
    source_domain = _source_domain_mask(context, raw_data, full_shape)
    if source_domain is not None:
        valid_mask = (
            source_domain if valid_mask is None else valid_mask & source_domain
        )
    data_bounds = tuple(value for size in full_shape for value in (0, size - 1))
    return data, full_shape, data_bounds, valid_mask


def _nonzero_range(low, up) -> tuple[float, float]:
    low, up = float(low), float(up)
    if low != up:
        return low, up
    padding = max(abs(low) * 1e-9, 1e-9)
    return low - padding, up + padding


def _full_energy_range(coords) -> tuple[float, float]:
    try:
        energy = np.asarray(coords["E"], dtype=np.float64)
    except (KeyError, TypeError, ValueError) as exc:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源能量坐标不可用。") from exc
    if energy.ndim != 1 or energy.size == 0 or not np.all(np.isfinite(energy)):
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源能量坐标无效。")
    return _nonzero_range(np.min(energy), np.max(energy))


def _normal_axis_key(axis_keys) -> str:
    keys = tuple(axis_keys)
    if len(keys) != 2 or len(set(keys)) != 2 or not set(keys).issubset(SPATIAL_KEYS):
        raise EdcOperationError(
            INVALID_SELECTION, "EDC 轴裁剪需要两个不同的空间轴。"
        )
    return next(key for key in SPATIAL_KEYS if key not in keys)


def _index_coordinate_range(coords, key, low, up) -> tuple[float, float]:
    try:
        values = np.asarray(coords[key], dtype=np.float64)
    except (KeyError, TypeError, ValueError) as exc:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源坐标不可用。") from exc
    if values.ndim != 1 or values.size == 0:
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源坐标不可用。")
    low, up = sorted((int(low), int(up)))
    if up < 0 or low >= values.size:
        raise EdcOperationError(EMPTY_SOURCE, "EDC 轴裁剪与来源坐标没有交集。")
    low, up = max(low, 0), min(up, values.size - 1)
    physical_low, physical_up = sorted((float(values[low]), float(values[up])))
    return physical_low, physical_up


def _full_coordinate_range(coords, key) -> tuple[float, float]:
    values = np.asarray(coords[key], dtype=np.float64)
    if values.ndim != 1 or values.size == 0 or not np.all(np.isfinite(values)):
        raise EdcOperationError(SOURCE_UNAVAILABLE, "EDC 来源坐标无效。")
    return _nonzero_range(np.min(values), np.max(values))


def _normal_axis_range(coords, normal_key, normal_index_bounds) -> tuple[float, float]:
    if normal_key == "E":
        return _full_energy_range(coords)
    if normal_index_bounds is None:
        raise EdcOperationError(
            INVALID_SELECTION, "XZ/YZ 的 EDC 选区需要法向索引范围。"
        )
    return _index_coordinate_range(coords, normal_key, *normal_index_bounds)


def _axis_volume_selection(selection, coords, normal_index_bounds) -> CropSelection:
    """把 2D 积分面选区补上法向范围，升成三维体选区。"""
    if selection.view != "2d":
        raise EdcOperationError(INVALID_SELECTION, "EDC 轴裁剪需要二维选区。")
    normal_key = _normal_axis_key(selection.axes)
    ranges = {
        key: selection.bounds[2 * index: 2 * index + 2]
        for index, key in enumerate(selection.axes)
    }
    ranges[normal_key] = _normal_axis_range(coords, normal_key, normal_index_bounds)
    return replace(
        selection,
        view="3d",
        axes=SPATIAL_KEYS,
        bounds=tuple(value for key in SPATIAL_KEYS for value in ranges[key]),
        logical_bounds=None,
    )


def _legacy_volume_selections(rect, coords, plot_axes, normal_index_bounds):
    """旧版矩形裁剪参数（索引矩形）对应的三维体选区。"""
    x_key, y_key = str(plot_axes["x_key"]), str(plot_axes["y_key"])
    normal_key = _normal_axis_key((x_key, y_key))
    ranges = {
        x_key: _index_coordinate_range(coords, x_key, rect["x_low"], rect["x_up"]),
        y_key: _index_coordinate_range(coords, y_key, rect["y_low"], rect["y_up"]),
    }
    normal_range = _normal_axis_range(coords, normal_key, normal_index_bounds)

    def selection(plot_ranges):
        volume_ranges = dict(plot_ranges)
        volume_ranges[normal_key] = normal_range
        return CropSelection(
            "3d",
            SPATIAL_KEYS,
            tuple(value for key in SPATIAL_KEYS for value in volume_ranges[key]),
        )

    if all(low == up for low, up in ranges.values()):
        first = dict(ranges)
        first[y_key] = _full_coordinate_range(coords, y_key)
        second = dict(ranges)
        second[x_key] = _full_coordinate_range(coords, x_key)
        return [selection(first), selection(second)]
    return [selection(ranges)]


def _restore_volume_crop(context, full_shape):
    """裁剪把体压成切片后，恢复成三维来源上下文。"""
    if context.get("view") != "2d":
        return context
    slice_info = context.get("slice_info") or {}
    collapsed_axis = int(slice_info["axis"])
    collapsed_index = int(slice_info["index"])
    bounds = [0] * 6
    bounds[2 * collapsed_axis: 2 * collapsed_axis + 2] = [
        collapsed_index,
        collapsed_index,
    ]
    axis_by_key = {"X": 0, "Y": 1, "E": 2}
    rect = context["plot_logical_bounds"]
    for prefix in ("x", "y"):
        axis = axis_by_key[context["plot_axes"][prefix + "_key"]]
        bounds[2 * axis] = int(rect[prefix + "_low"])
        bounds[2 * axis + 1] = int(rect[prefix + "_up"])
    restored = dict(
        context,
        view="3d",
        data=np.expand_dims(np.asarray(context["data"]), axis=collapsed_axis),
        full_shape=full_shape,
        data_bounds=tuple(bounds),
    )
    for key in ("spatial_valid_mask", "canvas_mask", "valid_mask"):
        if context.get(key) is not None:
            restored[key] = np.expand_dims(
                np.asarray(context[key], dtype=bool), axis=collapsed_axis
            )
    for key in ("slice_info", "plot_axes", "plot_logical_bounds", "crop_rect"):
        restored.pop(key, None)
    return restored


def legacy_crop_rectangle(params):
    """旧版 `crop_k_*`/`crop_e_*` 索引矩形；缺字段时返回 `None`。"""
    required = ("crop_k_low", "crop_k_up", "crop_e_low", "crop_e_up")
    if any(key not in params for key in required):
        return None
    return {
        "x_low": params["crop_k_low"],
        "x_up": params["crop_k_up"],
        "y_low": params["crop_e_low"],
        "y_up": params["crop_e_up"],
    }


def _apply_selection_at_rotation(context, selection, rotation_angle):
    context = dict(context, rotation_angle=float(rotation_angle))
    return apply_selection(context, selection, rotation_angle=float(rotation_angle))


def replay_axis_source_crops(
    *,
    page_kind,
    params,
    source_context,
    coords,
    raw_data,
    plot_axes,
    normal_index_bounds,
    rotation_angle,
):
    """在三维来源上按创建角度重放该轴积分页的裁剪／裁空历史。"""
    params = params or {}
    data, full_shape, data_bounds, valid_mask = spatial_source_from_context(
        source_context, coords, raw_data
    )
    replayed = dict(
        source_context,
        view="3d",
        data=data,
        coords=coords,
        full_shape=full_shape,
        data_bounds=data_bounds,
        rotation_angle=float(rotation_angle),
    )
    if valid_mask is not None and replayed.get("spatial_valid_mask") is None:
        replayed["spatial_valid_mask"] = valid_mask
    regions = list(params.get("crop_regions") or ())
    # 基础裁剪矩形由页面参数声明（crop_base_rect / 旧版 crop_* 字段），不再按页型分支。
    declared_rect = params.get("crop_base_rect")
    legacy_rect = legacy_crop_rectangle(params)
    base_rect = None
    if declared_rect is not None or legacy_rect is not None:
        base_rect = declared_rect if regions else legacy_rect
    selections = []
    if base_rect is not None:
        selections.extend(
            _legacy_volume_selections(base_rect, coords, plot_axes, normal_index_bounds)
        )
    selections.extend(
        _axis_volume_selection(
            selection_snapshot(region), coords, normal_index_bounds
        )
        for region in regions
    )
    for selection in selections:
        replayed = _apply_selection_at_rotation(replayed, selection, rotation_angle)
        if replayed.get("crop_empty"):
            raise EdcOperationError(
                EMPTY_SOURCE, "EDC 轴裁剪后没有剩余的三维来源数据。"
            )
        replayed = _restore_volume_crop(replayed, full_shape)
    return spatial_source_from_context(replayed, coords, raw_data)


def integrate_source_selection(source: EdcPreparedSource, selection) -> EdcCurveData:
    """在一个已准备来源上对一个选区积分，返回 EDC 曲线。"""
    selection_mask = selection_grid_mask(
        selection,
        source.coords,
        source.full_shape,
        rotation_angle=source.rotation_angle,
        normal_index_bounds=source.normal_index_bounds,
    )
    samples = np.where(selection_mask)
    if not samples[0].size:
        raise EdcOperationError(
            NO_VALID_SAMPLES, "EDC 选区与来源坐标没有交集。"
        )
    index_bounds = tuple(
        int(value)
        for axis in range(3)
        for value in (samples[axis].min(), samples[axis].max())
    )
    valid_mask = selection_mask
    if source.valid_mask is not None:
        source_mask = np.asarray(source.valid_mask, dtype=bool)
        if source_mask.shape != tuple(source.full_shape):
            compact_shape = tuple(
                source.data_bounds[2 * axis + 1] - source.data_bounds[2 * axis] + 1
                for axis in range(3)
            )
            if source_mask.shape != compact_shape:
                raise EdcOperationError(
                    SOURCE_UNAVAILABLE, "EDC 来源有效掩膜与其数据域不匹配。"
                )
            full_source_mask = np.zeros(tuple(source.full_shape), dtype=bool)
            slices = tuple(
                slice(source.data_bounds[2 * axis], source.data_bounds[2 * axis + 1] + 1)
                for axis in range(3)
            )
            full_source_mask[slices] = source_mask
            source_mask = full_source_mask
        valid_mask = valid_mask & source_mask
    curve = integrate_edc(
        source.data,
        source.coords["E"],
        index_bounds,
        valid_mask=valid_mask,
    )
    if curve is None or curve.energy.size == 0:
        raise EdcOperationError(
            NO_VALID_SAMPLES, "EDC 选区与已准备的来源 ROI 没有交集。"
        )
    return curve


def capture_context_for_source(source: EdcPreparedSource) -> dict:
    """按来源冻结选区创建几何用的上下文（与窗口渲染上下文无关）。"""
    context = {
        "view": source.view,
        "data": source.data,
        "coords": source.coords,
        "full_shape": tuple(int(size) for size in source.full_shape),
        "rotation_angle": float(source.rotation_angle),
    }
    if source.view == "2d":
        normal = tuple(int(value) for value in (source.normal_index_bounds or ()))
        context["slice_info"] = {
            "axis": int(source.axis_index),
            "index": normal[0],
            "range": normal,
        }
    return context


def selection_at_source_rotation(source: EdcPreparedSource, selection, rotation_angle):
    """把没有创建角度的选区冻结到来源角度与绝对逻辑边界上。"""
    if selection.rotation_angle is not None:
        return selection
    return capture_selection_geometry(
        capture_context_for_source(source),
        selection,
        rotation_angle=float(rotation_angle),
    )


def build_time_metadata(coords, time_indices, time_interval=None) -> dict:
    """按来源扫描坐标与时间索引生成逐曲线的时间元数据。"""
    delay_values = coords.get("delay") if hasattr(coords, "get") else None
    if delay_values is None:
        return {}
    delay = np.asarray(delay_values, dtype=np.float64)
    if delay.ndim != 1 or delay.size == 0:
        return {}
    low, up = (int(value) for value in time_indices)
    if not (0 <= low < delay.size and 0 <= up < delay.size):
        raise EdcOperationError(
            SOURCE_UNAVAILABLE, "EDC 时间区间超出来源坐标范围。"
        )
    metadata = {
        "source_t_index": low,
        "source_t_value": float(delay[low]),
        "source_t_indices": (low, up),
        "source_t_range": (float(delay[low]), float(delay[up])),
    }
    if time_interval is not None:
        metadata["time_interval"] = copy.deepcopy(time_interval)
    return metadata


def source_scope_metadata(source, scope_descriptor=None, export_metadata=None) -> dict:
    """来源数据域的导出元数据；`export_metadata` 由宿主提供。"""
    descriptor = scoped_descriptor_from_array(source.data)
    if scope_descriptor is not None:
        descriptor = scope_descriptor
    if callable(export_metadata):
        return copy.deepcopy(export_metadata(descriptor, source.coords))
    if descriptor is None or descriptor.is_full:
        return {
            "data_scope_id": np.asarray(["full"]),
            "data_scope_label": np.asarray(["完整数据"]),
        }
    return {
        "data_scope_id": np.asarray([descriptor.scope_id]),
        "data_scope_label": np.asarray([descriptor.label]),
        "roi_index_bounds": np.asarray(descriptor.spatial_bounds, dtype=np.int32),
        "roi_physical_bounds": descriptor.physical_bounds(source.coords),
    }


def freeze_edc_source(
    page_kind,
    params,
    *,
    data_scope_id,
    rotation_angle,
    clip_ranges=None,
    resolved_axis_params=None,
) -> dict:
    """结果页里冻结的来源快照：来源页类型、参数、数据域与创建角度。"""
    source_params = copy.deepcopy(params or {})
    # 轴积分来源由 resolved_axis_params / axis_index 参数声明；其余按主页来源冻结。
    axis_like = resolved_axis_params is not None or "axis_index" in (params or {})
    if axis_like:
        if resolved_axis_params is not None:
            source_params.update(copy.deepcopy(resolved_axis_params))
    else:
        source_params["home_slice_info"] = copy.deepcopy(
            (params or {}).get("home_slice_info")
        )
        if "clip_ranges" not in source_params:
            source_params["clip_ranges"] = copy.deepcopy(clip_ranges)
    return {
        "page_kind": str(page_kind),
        "params": source_params,
        "data_scope_id": str(data_scope_id or "full"),
        "rotation_angle": float(rotation_angle),
    }


# ------------------------------------------------------------------ 结果契约
@dataclass(frozen=True)
class EdcOperationResult:
    """选区 EDC 的纯计算结果：可直接组装成结果页，也可只做试算。"""

    page_kind: str
    title: str
    curves: tuple
    curve_metadata: tuple
    page_params: dict
    source_page_id: str
    source_title: str
    data_scope_id: str

    def to_summary_dict(self) -> dict:
        """只含 JSON 基础类型的摘要（不含逐点数组），可直接 `json.dumps()`。"""
        params = self.page_params
        return {
            "page_kind": self.page_kind,
            "title": self.title,
            "source_page_id": self.source_page_id,
            "source_page_kind": str(params.get("source_page_kind", "")),
            "source_view": str(params.get("source_view", "")),
            "curve_count": len(self.curves),
            "curves": [
                _curve_summary(curve, metadata)
                for curve, metadata in zip(self.curves, self.curve_metadata)
            ],
            "source_full_shape": json_value(params.get("source_full_shape", ())),
            "source_data_bounds": json_value(params.get("source_data_bounds", ())),
            "source_rotation_angle": json_value(
                params.get("source_rotation_angle", 0.0)
            ),
            "source_scope_metadata": json_value(
                params.get("source_scope_metadata", {})
            ),
            "time_interval": json_value(params.get("time_interval")),
        }


def json_value(value):
    """把任意值收敛成 JSON 基础类型（str / int / float / bool / list / dict / None）。"""
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    if isinstance(value, np.generic):
        return json_value(value.item())
    if isinstance(value, Mapping):
        return {str(key): json_value(item) for key, item in value.items()}
    if isinstance(value, np.ndarray):
        return json_value(value.tolist())
    if isinstance(value, (list, tuple, set, frozenset)):
        return [json_value(item) for item in value]
    return str(value)


def _finite_range(values):
    array = np.asarray(values, dtype=np.float64)
    finite = array[np.isfinite(array)]
    if not finite.size:
        return None
    return [float(finite.min()), float(finite.max())]


def _curve_summary(curve, metadata) -> dict:
    summary = {
        "curve_id": str(curve.get("curve_id", "")),
        "title": str(curve.get("title", "")),
        "label": str(curve.get("label", "")),
        "xlabel": str(curve.get("xlabel", "")),
        "source_title": str(curve.get("source_title", "")),
        "palette_slot": json_value(curve.get("palette_slot", 0)),
        "is_base": bool(curve.get("is_base", False)),
        "point_count": len(curve.get("x_data") or ()),
        "x_range": _finite_range(curve.get("x_data") or ()),
        "y_range": _finite_range(curve.get("y_data") or ()),
    }
    for key in (
        "selection_id",
        "selection_index",
        "operation",
        "index_bounds",
        "kx_range",
        "ky_range",
        "energy_range",
        "crop_rect",
        "source_t_index",
        "source_t_value",
        "source_t_indices",
        "source_t_range",
        "time_interval",
    ):
        if key in metadata:
            summary[key] = json_value(metadata[key])
    return summary


def curve_metadata_for(
    *, curve_id, selection_id, selection, curve, coords, time_metadata, selection_index
) -> dict:
    """一条曲线的冻结元数据：选区、索引与物理范围、时间区间。"""
    x_low, x_up, y_low, y_up, e_low, e_up = curve.index_bounds
    metadata = {
        "curve_id": curve_id,
        "selection_id": selection_id,
        "selection_index": int(selection_index),
        "selection": selection.to_dict(),
        "operation": selection.operation,
        "index_bounds": tuple(int(value) for value in curve.index_bounds),
        "crop_rect": {
            "x_low": int(x_low),
            "x_up": int(x_up),
            "y_low": int(y_low),
            "y_up": int(y_up),
        },
        "kx_range": (float(coords["X"][x_low]), float(coords["X"][x_up])),
        "ky_range": (float(coords["Y"][y_low]), float(coords["Y"][y_up])),
        "energy_range": (float(coords["E"][e_low]), float(coords["E"][e_up])),
    }
    metadata.update(copy.deepcopy(dict(time_metadata or {})))
    return metadata


def _number_text(value, format_number) -> str:
    if format_number is not None:
        return str(format_number(value))
    return f"{float(value):g}"


def selection_title(index, metadata, *, include_energy, format_number=None) -> str:
    """未改名选区的默认曲线标题：`EDC #n [kx …, ky …(, E …)]`。"""
    kx_low, kx_up = (
        _number_text(value, format_number) for value in metadata["kx_range"]
    )
    ky_low, ky_up = (
        _number_text(value, format_number) for value in metadata["ky_range"]
    )
    title = f"EDC #{index} [kx {kx_low}~{kx_up}, ky {ky_low}~{ky_up}"
    if include_energy:
        e_low, e_up = (
            _number_text(value, format_number) for value in metadata["energy_range"]
        )
        title += f", E {e_low}~{e_up}"
    return title + "]"


def _validate_selections_for_source(source, inputs) -> None:
    if source.edc_source_allowed is False:
        raise EdcOperationError(
            UNSUPPORTED_PAGE_KIND, "该来源页型不支持选区 EDC。"
        )
    if source.view == "3d":
        mismatched = any(item.selection.view != "3d" for item in inputs)
        if mismatched:
            raise EdcOperationError(
                INVALID_SELECTION, "三维 EDC 来源只接受三维选区。"
            )
        return
    if source.axis_index not in (0, 1, 2):
        raise EdcOperationError(
            UNSUPPORTED_PAGE_KIND, "EDC 需要 X、Y 或 E 轴积分页。"
        )
    expected_axes = set(SPATIAL_KEYS) - {SPATIAL_KEYS[source.axis_index]}
    mismatched = any(
        item.selection.view != "2d" or set(item.selection.axes) != expected_axes
        for item in inputs
    )
    if mismatched:
        raise EdcOperationError(
            INVALID_SELECTION, "二维 EDC 来源只接受与其积分面双轴匹配的选区。"
        )


def compute_edc_from_prepared_source(
    source: EdcPreparedSource,
    selections: Sequence[EdcSelectionInput],
    *,
    format_number: Optional[Callable[[float], Any]] = None,
) -> EdcOperationResult:
    """在已准备来源上对一组选区积分并组装结果载荷。

    语义与桌面既有实现一致：逐框积分、部分能量点 NaN 保留；任一选区空交集或全 NaN
    时整体失败（原子性），不产生半成品结果。
    """
    inputs = normalize_selection_inputs(selections)
    if not inputs:
        raise EdcOperationError(NO_SELECTIONS, "当前页面没有可用的 EDC 选区。")
    try:
        return _compute(source, inputs, format_number)
    except EdcOperationError:
        raise
    except (AttributeError, IndexError, KeyError, TypeError, ValueError) as exc:
        raise EdcOperationError(
            SOURCE_UNAVAILABLE, str(exc) or "EDC 来源不可用。"
        ) from exc


def _compute(source, inputs, format_number) -> EdcOperationResult:
    _validate_selections_for_source(source, inputs)
    integrated = []
    for item in inputs:
        selection = selection_at_source_rotation(
            source, item.selection, source.rotation_angle
        )
        curve = integrate_source_selection(source, selection)
        if np.all(np.isnan(curve.intensity)):
            raise EdcOperationError(
                NO_VALID_SAMPLES, "EDC 选区内没有有效强度样本。"
            )
        integrated.append((item, selection, curve))

    curves = []
    curve_metadata = []
    for index, (item, selection, curve) in enumerate(integrated):
        curve_id = uuid.uuid4().hex
        metadata = curve_metadata_for(
            curve_id=curve_id,
            selection_id=item.selection_id,
            selection=selection,
            curve=curve,
            coords=source.coords,
            time_metadata=source.time_metadata,
            selection_index=index + 1,
        )
        # 改过名的盒框用自定义名称；未改名沿用 EDC #n / 带坐标的标题。
        title = item.name or (
            f"EDC #{index + 1}"
            if len(integrated) > 1
            else selection_title(
                index + 1,
                metadata,
                include_energy=source.view == "3d" or source.axis_index in (0, 1),
                format_number=format_number,
            )
        )
        curves.append(
            {
                "curve_kind": "edc_curve",
                "curve_id": curve_id,
                "title": title,
                "source_title": str(source.source_title),
                "label": title,
                # 标签沿用 "Energy (eV)" 兼容旧快照；真实显示由 x_axis_key 走诚实标签。
                "xlabel": "Energy (eV)",
                "x_axis_key": "E",
                "x_data": np.asarray(curve.energy, dtype=np.float64).tolist(),
                "y_data": np.asarray(curve.intensity, dtype=np.float64).tolist(),
                "palette_slot": index,
                "is_base": index == 0,
            }
        )
        curve_metadata.append(metadata)

    page_kind = "edc_curve" if len(curves) == 1 else "curve_comparison_1d"
    title = (
        curves[0]["title"]
        if len(curves) == 1
        else f"EDC Curves ({len(curves)} selections)"
    )
    params = {
        "comparison_kind": "edc_curve",
        "x_match_policy": "per_curve",
        "base_curve": curves[0],
        "overlay_curves": curves[1:],
        "curve_metadata": curve_metadata,
        EDC_SOURCE_KEY: copy.deepcopy(dict(source.frozen_source or {})),
        "source_page_id": str(source.source_page_id),
        "source_page_kind": str(source.source_page_kind),
        "source_view": source.view,
        "source_full_shape": tuple(int(size) for size in source.full_shape),
        "source_data_bounds": tuple(int(value) for value in source.data_bounds),
        "source_scope_metadata": copy.deepcopy(dict(source.source_scope_metadata or {})),
        "source_rotation_angle": float(source.rotation_angle),
    }
    coord_sources = dict(getattr(source, "coord_sources", {}) or {})
    if coord_sources:
        params["source_coord_sources"] = copy.deepcopy(coord_sources)
        params["source_coord_units"] = copy.deepcopy(
            dict(getattr(source, "coord_units", {}) or {})
        )
    time_metadata = dict(source.time_metadata or {})
    if time_metadata.get("time_interval") is not None:
        params["time_interval"] = copy.deepcopy(time_metadata["time_interval"])
    return EdcOperationResult(
        page_kind=page_kind,
        title=title,
        curves=tuple(curves),
        curve_metadata=tuple(curve_metadata),
        page_params=params,
        source_page_id=str(source.source_page_id),
        source_title=str(source.source_title),
        data_scope_id=str(source.data_scope_id or "full"),
    )
