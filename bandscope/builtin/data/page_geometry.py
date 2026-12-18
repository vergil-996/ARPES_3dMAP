"""页面几何参数在新旧坐标之间的等价换算（纯数据，无 Qt 依赖）。

用于数据源原位定标与原地改轴：把页面参数里的物理范围
（`axis_interval` / `axis_domain` / `crop_regions` / `selections`）按
「旧物理 → 逻辑索引 → 新物理」换算；逻辑索引越界或轴语义变化、无法换算的
参数由 :func:`clear_geometry_params` 清理，由调用方提示用户。
"""
from __future__ import annotations

import copy
import math
from typing import Any, Dict, Iterable, Mapping, Optional, Set

import numpy as np

from bandscope.core.axis_mapping import interpolate_axis

SPATIAL_ROLES = ("X", "Y", "E")
_SCAN_ROLE = "delay"
_AXIS_INDEX_ROLES = {0: "X", 1: "Y", 2: "E"}
_SCAN_GEOMETRY_KEYS = ("frame_index", "time_range", "time_interval")
_SPATIAL_GEOMETRY_KEYS = (
    "axis_interval",
    "axis_domain",
    "crop_regions",
    "selections",
    "selection",
    "slice_info",
    "home_slice_info",
    "slice_axis",
    "slice_index",
    "crop_rect",
    "low",
    "up",
    "mid",
    "integral_low",
    "integral_up",
    "integral_mid",
)


def _axis_values(values: Any) -> np.ndarray:
    return np.asarray(values, dtype=np.float64).reshape(-1)


def physical_to_logical(values: Any, physical: float) -> float:
    """物理坐标 → 逻辑索引（含降序轴与外推，口径同 1.x AnalyzerCore）。"""
    coords = _axis_values(values)
    if coords.size <= 1:
        return 0.0
    target = float(physical)
    logical_axis = np.arange(coords.size, dtype=np.float64)
    diffs = np.diff(coords)
    if np.all(diffs >= 0):
        x_axis, y_axis = coords, logical_axis
    elif np.all(diffs <= 0):
        x_axis, y_axis = coords[::-1], logical_axis[::-1]
    else:
        return float(int(np.argmin(np.abs(coords - target))))
    return float(interpolate_axis(target, x_axis, y_axis, extrapolate=True))


def logical_to_physical(values: Any, logical: float) -> float:
    """逻辑索引 → 物理坐标（线性外推，口径同 1.x AnalyzerCore）。"""
    coords = _axis_values(values)
    if coords.size == 0:
        return float(logical)
    if coords.size == 1:
        return float(coords[0])
    logical_axis = np.arange(coords.size, dtype=np.float64)
    return float(interpolate_axis(float(logical), logical_axis, coords, extrapolate=True))


def changed_roles(
    old_coords: Mapping[str, Any],
    new_coords: Mapping[str, Any],
    roles: Iterable[str] = ("X", "Y", "E", _SCAN_ROLE),
) -> Set[str]:
    """返回坐标数组确实发生变化的角色集合。"""
    changed: Set[str] = set()
    for role in roles:
        old = _axis_values(old_coords.get(role, ()))
        new = _axis_values(new_coords.get(role, ()))
        if old.shape != new.shape or not np.array_equal(old, new):
            changed.add(str(role))
    return changed


def axis_mapping_changed(old_core: Any, new_core: Any) -> bool:
    """维度角色分配 / 扫描轴语义是否改变（改变后页面物理范围无法按角色换算）。"""
    old_assignment = getattr(old_core, "axis_assignment", None)
    new_assignment = getattr(new_core, "axis_assignment", None)
    if old_assignment is None or new_assignment is None:
        return True
    if dict(old_assignment.axis_roles) != dict(new_assignment.axis_roles):
        return True
    if list(old_assignment.role_order) != list(new_assignment.role_order):
        return True
    if bool(getattr(old_core, "has_scan_axis", False)) != bool(
        getattr(new_core, "has_scan_axis", False)
    ):
        return True
    return False


def _role_mapper(old_coords: Mapping[str, Any], new_coords: Mapping[str, Any], role: str):
    old_values = _axis_values(old_coords.get(role, ()))
    new_values = _axis_values(new_coords.get(role, ()))

    def map_value(value: Any) -> float:
        logical = physical_to_logical(old_values, float(value))
        mapped = logical_to_physical(new_values, logical)
        if not math.isfinite(mapped):
            raise ValueError("定标后的坐标范围包含非有限值。")
        return float(mapped)

    return map_value


def _map_pair(values: Dict[str, Any], low_key: str, up_key: str, map_value) -> None:
    if values.get(low_key) is not None:
        values[low_key] = map_value(values[low_key])
    if values.get(up_key) is not None:
        values[up_key] = map_value(values[up_key])
    if (
        values.get(low_key) is not None
        and values.get(up_key) is not None
        and values[low_key] > values[up_key]
    ):
        values[low_key], values[up_key] = values[up_key], values[low_key]


def _map_region(region: Any, mappers: Mapping[str, Any]) -> bool:
    if not isinstance(region, dict):
        return False
    axes = list(region.get("axes") or ())
    bounds = list(region.get("bounds") or ())
    changed = False
    for axis_index, key in enumerate(axes):
        bound_index = 2 * axis_index
        if key not in mappers or bound_index + 1 >= len(bounds):
            continue
        mapper = mappers[key]
        low = mapper(bounds[bound_index])
        up = mapper(bounds[bound_index + 1])
        region_bounds = min(low, up), max(low, up)
        if (
            not math.isclose(float(bounds[bound_index]), region_bounds[0], rel_tol=1e-12, abs_tol=0.0)
            or not math.isclose(float(bounds[bound_index + 1]), region_bounds[1], rel_tol=1e-12, abs_tol=0.0)
        ):
            changed = True
        bounds[bound_index] = region_bounds[0]
        bounds[bound_index + 1] = region_bounds[1]
    if changed:
        region["bounds"] = bounds
    return changed


def _map_selection(item: Any, mappers: Mapping[str, Any]) -> bool:
    if not isinstance(item, dict):
        return False
    nested = item.get("selection")
    if isinstance(nested, dict):
        return _map_region(nested, mappers)
    return _map_region(item, mappers)


def _page_axis_index_role(value: Any) -> Optional[str]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, np.integer)) and int(value) in _AXIS_INDEX_ROLES:
        return _AXIS_INDEX_ROLES[int(value)]
    if isinstance(value, str):
        name = value.strip().upper()
        if name in SPATIAL_ROLES:
            return name
    return None


def page_axis_role(params: Mapping[str, Any], page_kind: str = "") -> Optional[str]:
    """复刻 1.x `_axis_index_for_interval`：页面区间/域所属的轴角色。"""
    if not isinstance(params, Mapping):
        return None
    interval = params.get("axis_interval")
    if isinstance(interval, Mapping):
        key = interval.get("axis_key")
        if key in SPATIAL_ROLES:
            return str(key)
        if key in ("T", _SCAN_ROLE):
            return _SCAN_ROLE
    info = params.get("home_slice_info") or params.get("slice_info")
    if isinstance(info, Mapping):
        role = _page_axis_index_role(info.get("axis"))
        if role is not None:
            return role
    role = _page_axis_index_role(params.get("slice_axis"))
    if role is not None:
        return role
    if str(page_kind or "") == "builtin:home":
        return "X"
    role = _page_axis_index_role(params.get("axis_index", 0))
    return role or "X"


def remap_geometry_params(
    params: Mapping[str, Any],
    page_kind: str,
    old_coords: Mapping[str, Any],
    new_coords: Mapping[str, Any],
    roles: Optional[Iterable[str]] = None,
) -> Dict[str, Any]:
    """按旧→逻辑→新物理换算页面几何参数，只返回发生变化的键的深拷贝。"""
    if not isinstance(params, Mapping):
        return {}
    if roles is None:
        changed = changed_roles(old_coords, new_coords)
    else:
        changed = set(str(role) for role in roles)
    spatial_roles = [role for role in SPATIAL_ROLES if role in changed]
    mappers: Dict[str, Any] = {}
    if spatial_roles:
        for role in spatial_roles:
            mappers[role] = _role_mapper(old_coords, new_coords, role)
    updates: Dict[str, Any] = {}

    interval = params.get("axis_interval")
    if isinstance(interval, dict):
        axis_key = interval.get("axis_key")
        role = str(axis_key) if axis_key in ("X", "Y", "E", "delay", "T") else None
        if role == "T":
            role = _SCAN_ROLE
        if role is not None and role in changed:
            mapper = mappers.get(role) or _role_mapper(old_coords, new_coords, role)
            updated = copy.deepcopy(interval)
            _map_pair(updated, "minimum", "maximum", mapper)
            _map_pair(updated, "low", "up", mapper)
            updates["axis_interval"] = updated

    domain = params.get("axis_domain")
    if isinstance(domain, dict):
        role = page_axis_role(params, page_kind)
        if role is not None and role in changed:
            mapper = mappers.get(role) or _role_mapper(old_coords, new_coords, role)
            updated = copy.deepcopy(domain)
            _map_pair(updated, "minimum", "maximum", mapper)
            updates["axis_domain"] = updated

    regions = params.get("crop_regions")
    if isinstance(regions, (list, tuple)) and regions and spatial_roles:
        updated_regions = copy.deepcopy(list(regions))
        touched = False
        for region in updated_regions:
            if _map_region(region, mappers):
                touched = True
        if touched:
            updates["crop_regions"] = updated_regions

    for key in ("selections",):
        selections = params.get(key)
        if isinstance(selections, (list, tuple)) and selections and spatial_roles:
            updated_items = copy.deepcopy(list(selections))
            touched = False
            for item in updated_items:
                if _map_selection(item, mappers):
                    touched = True
            if touched:
                updates[key] = updated_items

    selection = params.get("selection")
    if isinstance(selection, dict) and spatial_roles:
        updated_selection = copy.deepcopy(selection)
        if _map_selection(updated_selection, mappers):
            updates["selection"] = updated_selection

    if _SCAN_ROLE in changed:
        time_interval = params.get("time_interval")
        if isinstance(time_interval, (list, tuple)) and len(time_interval) == 2:
            mapper = _role_mapper(old_coords, new_coords, _SCAN_ROLE)
            low = mapper(time_interval[0])
            up = mapper(time_interval[1])
            updates["time_interval"] = [min(low, up), max(low, up)]

    return updates


def clear_geometry_params(
    params: Mapping[str, Any], *, clear_scan: bool = False
) -> Dict[str, Any]:
    """返回无法换算参数的清理更新（只包含原本存在的键）。"""
    if not isinstance(params, Mapping):
        return {}
    updates: Dict[str, Any] = {}
    for key in _SPATIAL_GEOMETRY_KEYS:
        if key not in params:
            continue
        if key in ("crop_regions", "selections"):
            if params.get(key):
                updates[key] = []
        elif params.get(key) is not None:
            updates[key] = None
    if clear_scan:
        for key in _SCAN_GEOMETRY_KEYS:
            if key in params and params.get(key) is not None:
                updates[key] = None
    return updates


def clear_scan_params(params: Mapping[str, Any]) -> Dict[str, Any]:
    if not isinstance(params, Mapping):
        return {}
    return {
        key: None
        for key in _SCAN_GEOMETRY_KEYS
        if key in params and params.get(key) is not None
    }


__all__ = [
    "axis_mapping_changed",
    "changed_roles",
    "clear_geometry_params",
    "clear_scan_params",
    "logical_to_physical",
    "page_axis_role",
    "physical_to_logical",
    "remap_geometry_params",
]
