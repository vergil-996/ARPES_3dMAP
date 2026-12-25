# -*- coding: utf-8 -*-
"""裁剪/框选的纯逻辑层：数据快照 -> 裁剪上下文、默认选区与落盘参数。

本模块不导入 Qt，也不持有窗口或服务；所有数值几何都委托共享纯库
`bandscope.core.crop_model`，以保证与旧链路逐位一致的旋转重放语义。
"""
from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.core.crop_model import (
    CropSelection,
    SPATIAL_KEYS,
    SPATIAL_LABELS,
    apply_crop_regions,
    apply_selection as _apply_selection,
    capture_selection_geometry,
    reorient_volume_selection,
    selection_for_context,
)
from bandscope.core.result_1d import curve_mirror_offset

#: 画布工具 ID。
CROP_TOOL_ID = "builtin.crop_selection:crop"
SELECTION_TOOL_ID = "builtin.crop_selection:selection"
#: 两个工具在悬浮工具条上的锚点。
CROP_ANCHOR_ID = "anchor:tool.crop"
SELECTION_ANCHOR_ID = "anchor:tool.selection"
#: 浮窗/右键菜单的选区锚点。
SELECTION_MENU_ANCHOR_ID = "anchor:ctx.selection"
#: 框选次栏「新增框选范围」贡献项 ID。
NEW_REGION_ITEM_ID = "builtin.crop_selection:new_region"
#: 路径切片页型；保留供页面类型分支使用（2.0 起路径页也支持裁剪/框选）。
PATH_SLICE_PAGE_KIND = "builtin:path_slice"

#: 支持矩形/空间裁剪、置空和编号框选的视图。
CROP_ENABLED_VIEW_KINDS = ("2d", "3d")

#: 由曲线页服务提供逐曲线数据的内置页，支持横轴裁剪。
CURVE_CROP_PAGE_KINDS = frozenset(
    {
        "builtin:edc_curve",
        "builtin:slice_dos",
        "builtin:energy_dos",
        "builtin:generic_curve",
        "builtin:curve_comparison_1d",
        "builtin:log_curve",
        "builtin:generic_curves",
    }
)
CURVE_PAGE_KINDS = CURVE_CROP_PAGE_KINDS | {"edc_waterfall:waterfall"}
CURVE_VIEWS = ("1d", "1d_comparison")


def curve_crop_context(axes: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
    """曲线页服务返回原始物理坐标，画布翻转只改变竖线和指针的映射。"""
    if not axes.get("ok") or not axes.get("curves"):
        return None
    curves = axes["curves"]
    if axes.get("view") == "1d":
        result = dict(curves[0], view="1d")
    else:
        result = dict(view="1d_comparison", curves=curves)
    flipped = bool(axes.get("e_flipped"))
    offset = curve_mirror_offset(c["x_data"] for c in curves) if flipped else None
    label = axes.get("x_axis_key") or "横轴"
    if axes.get("x_unit"):
        label = f"{SPATIAL_LABELS.get(label, label)} ({axes['x_unit']})"
    result.update(xlabel=label, e_flip=flipped, mirror_offset=offset)
    extent = selection_for_context(result)
    if extent is None:
        return None
    result["x_range"] = extent.bounds[:2]
    # 多条曲线也可能只剩同一个 X。此时用画布扩展后的范围分开两条竖线。
    first_x = next(c["x_data"][0] for c in curves if len(c["x_data"]))
    result["single_x"] = all(np.all(np.asarray(c["x_data"]) == first_x) for c in curves)
    low, high = extent.bounds[2:]
    margin = max((high - low) * 0.1, 0.1 * max(abs(low), abs(high)), 1e-6)
    result["line_extent"] = (low - margin, high + margin)
    return result


def curve_plot_x(context: Mapping[str, Any], x: float) -> float:
    """镜像是自身的逆，画布与采样坐标沿用同一个转换。"""
    offset = context.get("mirror_offset")
    return x if offset is None else offset - x

#: 插件事件主题（仅使用自己的命名空间）。
EVENT_TOOL_ACTIVATED = "builtin.crop_selection.tool_activated"
EVENT_TOOL_DEACTIVATED = "builtin.crop_selection.tool_deactivated"
EVENT_DRAFT_CHANGED = "builtin.crop_selection.draft_changed"
EVENT_SELECTION_CHANGED = "builtin.crop_selection.selection_changed"
EVENT_ENTRIES_CHANGED = "builtin.crop_selection.entries_changed"
EVENT_APPLIED = "builtin.crop_selection.applied"


@dataclass(frozen=True)
class CropActionResult:
    """一次裁剪/置空操作的结构化结果（内部与命令回执共用）。"""

    ok: bool
    code: str
    message: str
    operation: str = "crop"
    source_page_id: Optional[str] = None
    page_id: Optional[str] = None
    view_id: Optional[str] = None
    focused: bool = False
    selection: Optional[Dict[str, Any]] = None
    rotation_angle: float = 0.0
    params: Optional[Dict[str, Any]] = None
    cropped: Any = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "message": self.message,
            "operation": self.operation,
            "source_page_id": self.source_page_id,
            "page_id": self.page_id,
            "view_id": self.view_id,
            "focused": self.focused,
            "selection": deepcopy(self.selection),
            "rotation_angle": self.rotation_angle,
            "params": deepcopy(self.params),
        }


def _role_of(axis: Any) -> Optional[str]:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    if role in SPATIAL_KEYS:
        return role
    label = str(getattr(axis, "label", "") or "").strip()
    if not label:
        return None
    if label in SPATIAL_KEYS:
        return label
    upper = label.upper()
    if upper in SPATIAL_KEYS:
        return upper
    return None


def _axis_specs_by_role(axes: Sequence[Any]) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for axis in axes or ():
        role = _role_of(axis)
        if role is not None and role not in result:
            result[role] = axis
    return result


def _axis_values(axis: Any) -> np.ndarray:
    return np.asarray(getattr(axis, "values", ()), dtype=float).reshape(-1)


def _match_axis_interval(axis_values: np.ndarray, full_values: np.ndarray) -> Optional[Tuple[int, int]]:
    """把当前显示轴上的首尾样本匹配回完整网格的 inclusive 索引区间。"""
    values = np.asarray(axis_values, dtype=float).reshape(-1)
    full = np.asarray(full_values, dtype=float).reshape(-1)
    if values.size == 0 or full.size == 0:
        return None
    scale = max(float(np.max(np.abs(full))), float(np.max(np.abs(values))), 1.0)
    tolerance = max(1e-9, 1e-7 * scale)
    first = int(np.argmin(np.abs(full - values[0])))
    last = int(np.argmin(np.abs(full - values[-1])))
    if abs(float(full[first]) - float(values[0])) > tolerance:
        return None
    if abs(float(full[last]) - float(values[-1])) > tolerance:
        return None
    low, high = sorted((first, last))
    if high - low + 1 != int(values.size):
        return None
    return low, high


def _data_kind_value(snapshot: Any) -> str:
    kind = getattr(snapshot, "kind", None)
    return str(getattr(kind, "value", kind) or "")


def _snapshot_view(snapshot: Any) -> str:
    kind = _data_kind_value(snapshot)
    array = np.asarray(getattr(snapshot, "array", ()))
    if kind == "3d" and array.ndim == 3:
        return "3d"
    if kind == "2d" and array.ndim == 2:
        return "2d"
    if kind == "1d" and array.ndim == 1:
        return "1d"
    # 兼容快照无 kind 或缺省字段时按数组维度推断（4D 原始体不用于裁剪）。
    if array.ndim == 3:
        return "3d"
    if array.ndim == 2:
        return "2d"
    if array.ndim == 1:
        return "1d"
    return ""


def _normalise_bounds(raw: Any) -> Optional[Tuple[int, int, int, int, int, int]]:
    if raw is None or isinstance(raw, (str, bytes)):
        return None
    try:
        values = tuple(int(item) for item in raw)
    except (TypeError, ValueError):
        return None
    if len(values) != 6:
        return None
    return values  # type: ignore[return-value]


def build_crop_context(
    snapshot: Any,
    page_params: Optional[Mapping[str, Any]] = None,
    full_axes: Optional[Sequence[Any]] = None,
) -> Optional[Dict[str, Any]]:
    """把只读 `DataSnapshot` 转成 `core.crop_model` 需要的上下文。

    与旧单体 `current_render_context` 保持同一口径：`data` 为快照原始方向数组，
    `coords` 为完整空间网格物理坐标，`data_bounds` 为当前显示数组在完整网格里的
    inclusive 边界，`full_shape` 为完整 `(X, Y, E)` 形状，`rotation_angle` /
    `e_flip` 来自快照显示映射。
    """
    if snapshot is None:
        return None
    array = np.asarray(getattr(snapshot, "array", None))
    if array is None or array.ndim not in (1, 2, 3):
        return None
    view = _snapshot_view(snapshot)
    if not view:
        return None
    metadata = getattr(snapshot, "metadata", None) or {}
    if not isinstance(metadata, Mapping):
        metadata = {}
    page_params = page_params if isinstance(page_params, Mapping) else {}
    snap_axes = tuple(getattr(snapshot, "axes", ()) or ())

    if view == "1d":
        x_values = _axis_values(snap_axes[0]) if snap_axes else np.arange(array.size, dtype=float)
        if x_values.size != array.size:
            x_values = np.arange(array.size, dtype=float)
        xlabel = str(getattr(snap_axes[0], "label", "") or "") if snap_axes else ""
        context = {
            "view": "1d",
            "data": array,
            "x_data": x_values,
            "y_data": array,
            "xlabel": xlabel or "横轴",
            "ylabel": "Intensity (a.u.)",
            "coords": {"X": x_values, "Y": np.arange(array.size, dtype=float), "E": np.arange(1, dtype=float)},
            "full_shape": (array.size, 1, 1),
            "e_flip": bool(getattr(snapshot, "e_flipped", False)),
            "rotation_angle": float(getattr(snapshot, "rotation_deg", 0.0) or 0.0),
        }
        valid = np.isfinite(array)
        mask = getattr(snapshot, "mask", None)
        if mask is not None and np.asarray(mask).shape == array.shape:
            valid = valid & np.asarray(mask, dtype=bool)
        context["crop_empty"] = not bool(np.any(valid))
        return context

    # ---- 空间角色与完整坐标 ----
    if view == "2d" and len(snap_axes) >= 2 and array.ndim == 2:
        x_len = int(_axis_values(snap_axes[0]).size)
        y_len = int(_axis_values(snap_axes[1]).size)
        if array.shape == (y_len, x_len) and array.shape != (x_len, y_len):
            array = np.ascontiguousarray(array.T)
    role_axes: Dict[str, Any] = {}
    synthetic_roles = set()
    full_role_axes = _axis_specs_by_role(full_axes or ())
    if view == "3d":
        if len(snap_axes) < 3:
            return None
        axis_roles: list = []
        for index, axis in enumerate(snap_axes[:3]):
            role = _role_of(axis)
            if role is None or role in role_axes:
                remaining = [key for key in SPATIAL_KEYS if key not in role_axes]
                role = remaining[0] if remaining else SPATIAL_KEYS[index]
                synthetic_roles.add(role)
            role_axes[role] = axis
            axis_roles.append(role)
        plot_roles = tuple(axis_roles)
        normal_role = None
    else:
        if len(snap_axes) < 2:
            return None
        axis_roles = []
        for index, axis in enumerate(snap_axes[:2]):
            role = _role_of(axis)
            if role is None or role in role_axes:
                remaining = [key for key in SPATIAL_KEYS if key not in role_axes]
                fallback = remaining[0] if remaining else SPATIAL_KEYS[index]
                role = fallback
                synthetic_roles.add(role)
            role_axes[role] = axis
            axis_roles.append(role)
        plot_roles = tuple(axis_roles)
        normal_role = next((key for key in SPATIAL_KEYS if key not in plot_roles), None)
        if normal_role is None:
            return None

    source_shape_raw = metadata.get("source_shape")
    source_shape: Optional[Tuple[int, ...]] = None
    if source_shape_raw is not None and not isinstance(source_shape_raw, (str, bytes)):
        try:
            candidate = tuple(int(value) for value in source_shape_raw)
        except (TypeError, ValueError):
            candidate = ()
        if len(candidate) >= 3 and all(value > 0 for value in candidate[:3]):
            source_shape = candidate[:3]

    # 完整空间坐标：优先 `data.list_axes`，缺失角色用快照轴或索引补齐。
    coords: Dict[str, np.ndarray] = {}
    for role in SPATIAL_KEYS:
        if role in synthetic_roles:
            axis = role_axes.get(role)
        else:
            axis = full_role_axes.get(role) or role_axes.get(role)
        if axis is not None:
            values = _axis_values(axis)
            if values.size:
                coords[role] = values
    if view == "3d":
        for role in SPATIAL_KEYS:
            if role not in coords:
                return None
        full_shape = tuple(int(coords[role].size) for role in SPATIAL_KEYS)
        if source_shape is not None:
            # 当前体可能只是来源体的裁剪结果；完整网格以完整坐标轴长度为准。
            derived = tuple(int(coords[role].size) for role in SPATIAL_KEYS)
            if source_shape != derived and all(
                coords[role].size >= 1 for role in SPATIAL_KEYS
            ):
                full_shape = derived
    else:
        slice_meta = metadata.get("slice")
        normal_index = 0
        slice_axis_role = None
        if isinstance(slice_meta, Mapping):
            slice_axis_role = str(slice_meta.get("axis", "") or "").strip().upper()
            raw_index = slice_meta.get("index")
            if raw_index is not None and not isinstance(raw_index, bool):
                try:
                    normal_index = max(0, int(raw_index))
                except (TypeError, ValueError):
                    normal_index = 0
        if slice_axis_role in SPATIAL_KEYS and slice_axis_role != normal_role:
            # 元数据法向轴与坐标轴推断不一致时以法向缺失轴为准。
            if slice_axis_role in plot_roles:
                normal_role = next(
                    (key for key in SPATIAL_KEYS if key not in plot_roles), normal_role
                )
        if source_shape is not None:
            shape_map = {role: source_shape[index] for index, role in enumerate(SPATIAL_KEYS)}
        else:
            shape_map = {}
        for role in plot_roles:
            if role in coords:
                shape_map[role] = int(coords[role].size)
            else:
                axis = role_axes.get(role)
                size = int(_axis_values(axis).size) if axis is not None else int(np.asarray(array).shape[plot_roles.index(role)])
                shape_map[role] = max(size, 1)
                coords[role] = np.arange(shape_map[role], dtype=float)
        if normal_role in coords and coords[normal_role].size:
            normal_size = int(coords[normal_role].size)
        else:
            normal_size = shape_map.get(normal_role, normal_index + 1)
        if normal_size <= normal_index:
            normal_size = normal_index + 1
        shape_map[normal_role] = int(normal_size)
        if normal_role not in coords:
            coords[normal_role] = np.arange(normal_size, dtype=float)
        full_shape = tuple(int(shape_map.get(role, 1)) for role in SPATIAL_KEYS)

    # ---- 当前显示数组在完整网格中的边界 ----
    axis_bounds: Dict[str, Tuple[int, int]] = {}
    for role in SPATIAL_KEYS:
        axis = role_axes.get(role)
        if axis is not None and role in coords:
            matched = _match_axis_interval(_axis_values(axis), coords[role])
            if matched is not None:
                axis_bounds[role] = matched
    bounds = _normalise_bounds(metadata.get("crop_bounds"))
    if bounds is None:
        bounds_list: list = []
        for role_index, role in enumerate(SPATIAL_KEYS):
            if view == "3d":
                pair = axis_bounds.get(role)
                if pair is None:
                    pair = (0, max(0, full_shape[role_index] - 1))
                low, high = pair
            elif role in plot_roles:
                pair = axis_bounds.get(role)
                if pair is not None:
                    low, high = pair
                else:
                    pos = plot_roles.index(role)
                    if pos < array.ndim:
                        high = max(0, int(array.shape[pos]) - 1)
                    else:
                        high = max(0, full_shape[role_index] - 1)
                    low = 0
            else:
                slice_meta = metadata.get("slice")
                index = 0
                if isinstance(slice_meta, Mapping) and str(slice_meta.get("axis", "")).upper() == role:
                    try:
                        index = max(0, int(slice_meta.get("index", 0)))
                    except (TypeError, ValueError):
                        index = 0
                else:
                    axis_index_raw = page_params.get("axis_index")
                    if axis_index_raw is not None and not isinstance(axis_index_raw, bool):
                        try:
                            axis_index = int(axis_index_raw)
                        except (TypeError, ValueError):
                            axis_index = -1
                        if axis_index in (0, 1, 2) and SPATIAL_KEYS[axis_index] == role:
                            try:
                                index = max(
                                    0,
                                    int(page_params.get("mid", page_params.get("low", 0)) or 0),
                                )
                            except (TypeError, ValueError):
                                index = 0
                low = high = index
            bounds_list.extend((int(low), int(high)))
        bounds = tuple(bounds_list)  # type: ignore[assignment]
    else:
        # 边界必须落在完整网格内；越界说明快照与完整坐标不匹配，保守回收边界。
        clamped = list(bounds)
        for role_index, role in enumerate(SPATIAL_KEYS):
            limit = max(0, int(full_shape[role_index]) - 1)
            low, high = int(clamped[2 * role_index]), int(clamped[2 * role_index + 1])
            low, high = min(max(0, low), limit), min(max(0, high), limit)
            if low > high:
                low, high = high, low
            clamped[2 * role_index:2 * role_index + 2] = [low, high]
        bounds = tuple(clamped)  # type: ignore[assignment]

    context: Dict[str, Any] = {
        "view": view,
        "data": array,
        "coords": {role: np.asarray(coords[role], dtype=float) for role in SPATIAL_KEYS},
        "full_shape": full_shape,
        "data_bounds": bounds,
        "e_flip": bool(getattr(snapshot, "e_flipped", False)),
        "rotation_angle": float(getattr(snapshot, "rotation_deg", 0.0) or 0.0),
    }

    if view == "2d":
        x_key, y_key = plot_roles[0], plot_roles[1]
        x_axis = role_axes.get(x_key) or full_role_axes.get(x_key)
        y_axis = role_axes.get(y_key) or full_role_axes.get(y_key)
        context["plot_axes"] = {
            "x_key": x_key,
            "y_key": y_key,
            "x_label": SPATIAL_LABELS.get(x_key, x_key),
            "y_label": SPATIAL_LABELS.get(y_key, y_key),
        }
        context["plot_logical_bounds"] = {
            "x_low": int(bounds[2 * SPATIAL_KEYS.index(x_key)]),
            "x_up": int(bounds[2 * SPATIAL_KEYS.index(x_key) + 1]),
            "y_low": int(bounds[2 * SPATIAL_KEYS.index(y_key)]),
            "y_up": int(bounds[2 * SPATIAL_KEYS.index(y_key) + 1]),
        }
        slice_info: Dict[str, Any] = {"axis": int(SPATIAL_KEYS.index(normal_role))}
        slice_meta = metadata.get("slice")
        if isinstance(slice_meta, Mapping) and str(slice_meta.get("axis", "")).upper() == normal_role:
            raw_index = slice_meta.get("index")
            if raw_index is not None and not isinstance(raw_index, bool):
                try:
                    slice_info["index"] = max(0, int(raw_index))
                except (TypeError, ValueError):
                    pass
        if "index" not in slice_info:
            slice_info["index"] = int(bounds[2 * SPATIAL_KEYS.index(normal_role)])
        axis_index_raw = page_params.get("axis_index")
        if axis_index_raw is not None and not isinstance(axis_index_raw, bool):
            try:
                axis_index_param = int(axis_index_raw)
            except (TypeError, ValueError):
                axis_index_param = -1
            if axis_index_param == slice_info["axis"]:
                try:
                    mid_value = int(page_params.get("mid", page_params.get("low", slice_info["index"])) or 0)
                    slice_info["index"] = max(0, mid_value)
                except (TypeError, ValueError):
                    pass
                if page_params.get("low") is not None and page_params.get("up") is not None:
                    try:
                        low_index = int(page_params.get("low"))
                        up_index = int(page_params.get("up"))
                        slice_info["range"] = (min(low_index, up_index), max(low_index, up_index))
                        slice_info["mode"] = "integral"
                    except (TypeError, ValueError):
                        pass
        # 轴积分页的求和区间由页参数声明（home_slice_info / slice_info.range）。
        for key in ("home_slice_info", "slice_info"):
            candidate = page_params.get(key)
            if not isinstance(candidate, Mapping):
                continue
            try:
                axis_index = int(candidate.get("axis"))
            except (TypeError, ValueError):
                continue
            axis_index = axis_index if axis_index in (0, 1, 2) else None
            if axis_index != slice_info["axis"]:
                continue
            raw_range = candidate.get("range")
            if isinstance(raw_range, (list, tuple)) and len(raw_range) == 2:
                try:
                    low, high = sorted((int(raw_range[0]), int(raw_range[1])))
                except (TypeError, ValueError):
                    continue
                slice_info["range"] = (low, high)
                slice_info["index"] = int(candidate.get("index", slice_info["index"]))
                break
            if "index" in candidate and candidate.get("index") is not None:
                try:
                    slice_info["index"] = max(0, int(candidate.get("index")))
                except (TypeError, ValueError):
                    pass
        context["slice_info"] = slice_info

    mask = getattr(snapshot, "mask", None)
    if mask is not None:
        mask_array = np.asarray(mask)
        if mask_array.shape == array.shape:
            context["spatial_valid_mask"] = mask_array

    valid = np.isfinite(array)
    if "spatial_valid_mask" in context:
        valid = valid & np.asarray(context["spatial_valid_mask"], dtype=bool)
    context["crop_empty"] = not bool(np.any(valid)) if array.size else True
    return context


def build_path_crop_context(snapshot: Any) -> Optional[Dict[str, Any]]:
    """把路径切片页只读快照转成裁剪上下文（X=路径 k，E=本页能量，Y=单点）。

    路径页的 2D 网格坐标是页面采样序号网格：`coords` 始终取快照元数据里的
    整页网格（`path_k_full` / `path_e_full`），`plot_logical_bounds` 与
    `data_bounds` 取当前显示裁剪窗（`path_k_trim` / `path_e_trim`）。不使用
    `data.list_axes` 的来源完整轴；`rotation_angle` 固定 0.0，路径页不做 XY 旋转。
    """
    if snapshot is None:
        return None
    metadata = getattr(snapshot, "metadata", None) or {}
    if not isinstance(metadata, Mapping):
        return None
    if metadata.get("path_k_full") is None or metadata.get("path_e_full") is None:
        return None
    try:
        k_full = np.asarray(metadata.get("path_k_full"), dtype=float).reshape(-1)
        e_full = np.asarray(metadata.get("path_e_full"), dtype=float).reshape(-1)
    except (TypeError, ValueError):
        return None
    nk, ne = int(k_full.size), int(e_full.size)
    if nk <= 0 or ne <= 0:
        return None
    try:
        array = np.asarray(getattr(snapshot, "array", None), dtype=float)
    except (TypeError, ValueError):
        return None
    if array.ndim != 2 or array.size == 0:
        return None
    def _trim(key: str, size: int) -> Tuple[int, int]:
        raw = metadata.get(key)
        try:
            values = tuple(int(item) for item in raw)
        except (TypeError, ValueError):
            values = ()
        if len(values) != 2:
            return 0, size - 1
        low, high = sorted(values)
        low = min(max(0, low), size - 1)
        high = min(max(0, high), size - 1)
        return low, high

    k_lo, k_hi = _trim("path_k_trim", nk)
    e_lo, e_hi = _trim("path_e_trim", ne)
    # 快照数组只含当前显示窗（已裁剪页不含窗口外采样）；窗口位置由
    # plot_logical_bounds / data_bounds 表达，数组形状必须与窗口一致。
    nk_window = k_hi - k_lo + 1
    ne_window = e_hi - e_lo + 1
    # 路径页快照按渲染面约定存 (E, k)，两维同长时以该约定为准；裁剪模型统一按 (k, E) 组织。
    transposed = False
    if array.shape == (ne_window, nk_window):
        data = np.ascontiguousarray(array.T)
        transposed = True
    elif array.shape == (nk_window, ne_window):
        data = np.ascontiguousarray(array)
    else:
        return None
    coords = {
        "X": np.array(k_full, dtype=float, copy=True),
        "Y": np.zeros(1, dtype=float),
        "E": np.array(e_full, dtype=float, copy=True),
    }
    valid = np.isfinite(data)
    mask = getattr(snapshot, "mask", None)
    spatial_mask = None
    if mask is not None:
        candidate = np.asarray(mask)
        # 掩膜与快照数组同向存储：数组发生 (E, k) -> (k, E) 转置时掩膜同步转置。
        if transposed and candidate.shape == array.shape:
            candidate = candidate.T
        if candidate.shape == data.shape:
            spatial_mask = np.ascontiguousarray(candidate.astype(bool))
            valid = valid & spatial_mask
    context: Dict[str, Any] = {
        "view": "2d",
        "data": data,
        "coords": coords,
        "full_shape": (nk, 1, ne),
        "data_bounds": (k_lo, k_hi, 0, 0, e_lo, e_hi),
        "plot_axes": {
            "x_key": "X",
            "y_key": "E",
            "x_label": "k",
            "y_label": "E",
        },
        "plot_logical_bounds": {
            "x_low": k_lo,
            "x_up": k_hi,
            "y_low": e_lo,
            "y_up": e_hi,
        },
        "slice_info": {"axis": 1, "index": 0},
        "rotation_angle": 0.0,
        "e_flip": bool(getattr(snapshot, "e_flipped", False)),
        "crop_empty": not bool(np.any(valid)) if data.size else True,
    }
    if spatial_mask is not None:
        context["spatial_valid_mask"] = spatial_mask
    return context


def view_axes_labels(context: Mapping[str, Any]) -> Tuple[str, ...]:
    """兼容旧 `axis_labels`：返回该上下文对应视图的坐标轴标签。"""
    view = str(context.get("view", ""))
    if view == "3d":
        return tuple(SPATIAL_LABELS[key] for key in SPATIAL_KEYS)
    if view == "2d":
        plot_axes = context.get("plot_axes") or {}
        return (
            SPATIAL_LABELS.get(plot_axes.get("x_key"), str(plot_axes.get("x_key", ""))),
            SPATIAL_LABELS.get(plot_axes.get("y_key"), str(plot_axes.get("y_key", ""))),
        )
    return (str(context.get("xlabel", "横轴")), str(context.get("ylabel", "Intensity (a.u.)")))


def selection_for(crop_context: Optional[Mapping[str, Any]], *, e_flip: bool = False):
    """按上下文生成整幅默认选区；空上下文/空数据返回 None。"""
    if not crop_context:
        return None
    return selection_for_context(dict(crop_context), e_flip=bool(e_flip))


def default_crop_selection(crop_context: Optional[Mapping[str, Any]], *, e_flip: Optional[bool] = None):
    """裁剪草稿默认范围：三维取整幅，二维和曲线内缩一成。"""
    if not crop_context:
        return None
    flip = bool(crop_context.get("e_flip", False)) if e_flip is None else bool(e_flip)
    default = selection_for_context(dict(crop_context), e_flip=flip)
    if default is None or default.view == "3d":
        return default
    if default.view in CURVE_VIEWS:
        bounds = crop_context.get("initial_x_range", default.bounds[:2])
        default = replace(default, axes=default.axes[:1], bounds=bounds)
    elif default.view != "2d":
        return default
    bounds = []
    for low, high in zip(default.bounds[::2], default.bounds[1::2]):
        inset = (high - low) * 0.1
        bounds.extend((low + inset, high - inset))
    selection = replace(default, bounds=tuple(bounds))
    # 稀疏曲线的有效采样可能只在两端，避免打开工具时默认选中空区间。
    if default.view in CURVE_VIEWS and _apply_selection(crop_context, selection).get("crop_empty"):
        return default
    return selection


def default_box_selection(
    crop_context: Optional[Mapping[str, Any]],
    *,
    e_flip: Optional[bool] = None,
    existing_count: int = 0,
):
    """框选新建盒框的默认内缩：连续新建逐级向中心收缩，避开完全重叠。"""
    if not crop_context:
        return None
    flip = bool(crop_context.get("e_flip", False)) if e_flip is None else bool(e_flip)
    default = selection_for_context(dict(crop_context), e_flip=flip)
    if default is None:
        return None
    fraction = 0.0
    if default.view == "2d":
        fraction = 0.1 if not existing_count else 0.4 - 0.2 / (2 ** (existing_count - 1))
    elif existing_count:
        fraction = 0.4 - 0.3 / (2 ** (existing_count - 1))
    if fraction:
        bounds = []
        for low, high in zip(default.bounds[::2], default.bounds[1::2]):
            inset = (high - low) * fraction
            bounds.extend((low + inset, high - inset))
        default = replace(default, bounds=tuple(bounds))
    return default


def reorient_selection(crop_context: Optional[Mapping[str, Any]], selection, e_flip: bool):
    """切换 E 翻转时保留绝对体素位置，仅更新记录的显示方向。"""
    if selection is None:
        return None
    return reorient_volume_selection(dict(crop_context) if crop_context else {}, selection, bool(e_flip))


def capture_geometry(
    crop_context: Mapping[str, Any],
    selection: CropSelection,
    *,
    rotation_angle: Optional[float] = None,
) -> CropSelection:
    """冻结创建角度与完整网格逻辑边界；直接委托共享纯库。"""
    return capture_selection_geometry(
        dict(crop_context), selection, rotation_angle=rotation_angle
    )


def apply_selection(
    crop_context: Mapping[str, Any],
    selection: CropSelection,
    *,
    rotation_angle: Optional[float] = None,
) -> Dict[str, Any]:
    """在当前精确旋转网格上应用一次选区；不重采样原始强度。"""
    return _apply_selection(
        dict(crop_context), selection, rotation_angle=rotation_angle
    )


def replay_regions(
    crop_context: Mapping[str, Any],
    regions: Sequence[Any],
    *,
    rotation_angle: Optional[float] = None,
) -> Dict[str, Any]:
    """按顺序重放 `crop_regions` 链（每个区域保留自己的创建几何）。"""
    return apply_crop_regions(
        dict(crop_context), list(regions or ()), rotation_angle=rotation_angle
    )


def canonical_region_selection(
    crop_context: Mapping[str, Any], selection: CropSelection
) -> CropSelection:
    """把 3D E 翻转选区规范成原始物理坐标（`e_flip=False`）后落盘。

    与旧单体一致：E 翻转只是显示镜像，逻辑边界不变；落盘物理边界取完整轴坐标在
    逻辑区间端点的值并逐轴升序排列，后续页面与切片控件始终使用原物理域。
    """
    if selection.view != "3d" or not selection.e_flip:
        return selection
    captured = selection
    if captured.logical_bounds is None:
        angle = captured.rotation_angle
        if angle is None:
            angle = crop_context.get("rotation_angle", 0.0)
        captured = capture_selection_geometry(
            dict(crop_context), captured, rotation_angle=angle
        )
    logical = captured.logical_bounds
    if logical is None:
        return captured
    coords = crop_context.get("coords") or {}
    bounds: list = []
    for index, role in enumerate(captured.axes):
        low, high = sorted((int(logical[2 * index]), int(logical[2 * index + 1])))
        values = np.asarray(coords.get(role, ()), dtype=float).reshape(-1)
        if values.size == 0:
            return captured
        low = min(max(0, low), values.size - 1)
        high = min(max(0, high), values.size - 1)
        pair = sorted((float(values[low]), float(values[high])))
        bounds.extend(pair)
    return replace(captured, bounds=tuple(bounds), e_flip=False)


def build_child_params(
    source_params: Optional[Mapping[str, Any]], region: CropSelection, *, source_page_id: str = ""
) -> Dict[str, Any]:
    """复制来源参数。每次截取曲线前需先重放当时已应用的去噪。"""
    params = deepcopy(dict(source_params or {}))
    params.pop("inherit_camera_from", None)
    if region.view in CURVE_VIEWS and len(region.bounds) == 2:
        steps = list(params.get("curve_x_crops") or ())
        steps.append({"bounds": list(region.bounds), "source_page_id": source_page_id})
        params["curve_x_crops"] = steps
        return params
    regions = list(params.get("crop_regions") or [])
    regions.append(region.to_dict())
    params["crop_regions"] = regions
    return params


__all__ = [
    "CROP_ANCHOR_ID",
    "CROP_TOOL_ID",
    "CropActionResult",
    "EVENT_APPLIED",
    "EVENT_DRAFT_CHANGED",
    "EVENT_ENTRIES_CHANGED",
    "EVENT_SELECTION_CHANGED",
    "EVENT_TOOL_ACTIVATED",
    "EVENT_TOOL_DEACTIVATED",
    "CROP_ENABLED_VIEW_KINDS",
    "CURVE_PAGE_KINDS",
    "CURVE_CROP_PAGE_KINDS",
    "CURVE_VIEWS",
    "curve_crop_context",
    "curve_plot_x",
    "NEW_REGION_ITEM_ID",
    "PATH_SLICE_PAGE_KIND",
    "SELECTION_ANCHOR_ID",
    "SELECTION_MENU_ANCHOR_ID",
    "SELECTION_TOOL_ID",
    "apply_selection",
    "build_child_params",
    "build_path_crop_context",
    "build_crop_context",
    "canonical_region_selection",
    "capture_geometry",
    "default_box_selection",
    "default_crop_selection",
    "reorient_selection",
    "replay_regions",
    "selection_for",
    "view_axes_labels",
]
