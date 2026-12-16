# -*- coding: utf-8 -*-
"""``builtin:home`` 页面类型：主页三维体显示与独立视图控制器。"""
from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, Dict, Mapping, Optional

import numpy as np

from bandscope.builtin.display_controls.render_support import (
    integrate_metadata,
    replay_crop_regions,
    rotate_volume_xy,
    rotation_valid_mask,
)
from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import ExportPayload
from bandscope.core.axis_interval import AxisInterval, AxisSpace, nearest_index
from bandscope.core.axis_units import resolve_axis_unit
from bandscope.core.display_style import new_display_style, resolved_display_style
from bandscope.core.interval_binding import (
    INTERVAL_KIND_AXIS,
    INTERVAL_KIND_TIME,
    IntervalBinding,
)
from bandscope.core.slice_locator_scene import SliceLocatorScene

#: 数据服务从页面 params 读取的显示状态键（与 ``builtin.data`` 的 _KNOWN_DISPLAY_KEYS 对齐）。
_DISPLAY_KEYS = (
    "frame_index",
    "time_range",
    "slice_axis",
    "slice_index",
    "slice_info",
    "crop_bounds",
    "mask",
    "e_flipped",
    "z_rotated",
    "rotation_deg",
    "denoise",
    "applied_ops",
)


def _page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _axis_role(axis: Any, index: int = 0) -> str:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    if role in ("X", "Y", "E"):
        return role
    return ("X", "Y", "E")[index % 3]


def _coords_by_role(axes: Any) -> Dict[str, np.ndarray]:
    result: Dict[str, np.ndarray] = {}
    axes = tuple(axes or ())
    for index, axis in enumerate(axes[:3]):
        role = _axis_role(axis, index)
        result[role] = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
    for role in ("X", "Y", "E"):
        if role not in result:
            result[role] = np.arange(1, dtype=np.float64)
    return result


def _axis_with_values(axis: Any, values: Any) -> Any:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    diffs = np.diff(arr) if arr.size >= 2 else np.asarray([], dtype=np.float64)
    monotonic = bool(diffs.size == 0 or np.all(diffs > 0) or np.all(diffs < 0))
    uniform = bool(diffs.size == 0 or np.allclose(diffs, diffs[0], rtol=1e-9, atol=1e-12))
    return replace(axis, values=arr, is_monotonic=monotonic, is_uniform=uniform)


def _normalize_home_params(raw: Any) -> Dict[str, Any]:
    params = copy.deepcopy(dict(raw)) if isinstance(raw, Mapping) else {}
    if "frame_index" in params and params["frame_index"] is not None:
        value = params["frame_index"]
        if isinstance(value, bool):
            raise ValueError("frame_index 必须是整数。")
        try:
            params["frame_index"] = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("frame_index 必须是整数。") from exc
    if "time_range" in params and params["time_range"] is not None:
        value = params["time_range"]
        if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)) or len(value) != 2:
            raise ValueError("time_range 必须是两个帧索引的序列。")
        converted = []
        for item in value:
            if isinstance(item, bool):
                raise ValueError("time_range 只能包含整数帧索引。")
            try:
                converted.append(int(item))
            except (TypeError, ValueError) as exc:
                raise ValueError("time_range 只能包含整数帧索引。") from exc
        params["time_range"] = converted
    if params.get("frame_index") is not None and params.get("time_range") is not None:
        raise ValueError("主页参数不能同时设置 frame_index 与 time_range。")
    if "e_flipped" in params:
        params["e_flipped"] = bool(params["e_flipped"])
    if "z_rotated" in params:
        params["z_rotated"] = bool(params["z_rotated"])
    if "rotation_deg" in params and params["rotation_deg"] is not None:
        value = params["rotation_deg"]
        if isinstance(value, bool):
            raise ValueError("rotation_deg 必须是有限数值。")
        try:
            number = float(value)
        except (TypeError, ValueError) as exc:
            raise ValueError("rotation_deg 必须是有限数值。") from exc
        if number != number or abs(number) == float("inf"):
            raise ValueError("rotation_deg 必须是有限数值。")
        params["rotation_deg"] = number
    return params

#: 空间轴下标 → 角色名（与数据服务 / 切片参数口径一致）。
_SPATIAL_ROLES = ("X", "Y", "E")


def _looks_like_index_coords(values: Any) -> bool:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return True
    forward = np.arange(arr.size, dtype=np.float64)
    backward = forward[::-1]
    return bool(np.allclose(arr, forward) or np.allclose(arr, backward))


def _axis_space_from_spec(axis: Any, *, key: str) -> AxisSpace:
    values = np.asarray(getattr(axis, "values", ()), dtype=np.float64).reshape(-1)
    label = str(getattr(axis, "label", "") or "").strip()
    unit = str(getattr(axis, "unit", "") or "").strip()
    if key == "delay":
        label = label or "时间"
        unit = resolve_axis_unit("delay", unit)
    source = "index" if _looks_like_index_coords(values) else "file"
    return AxisSpace(key, values, label=label or None, unit=unit, source=source)


def _apply_axis_domain(space: AxisSpace, params: Mapping[str, Any]) -> None:
    domain = params.get("axis_domain")
    if not isinstance(domain, Mapping):
        return
    minimum = domain.get("minimum")
    maximum = domain.get("maximum")
    if minimum is None or maximum is None:
        return
    try:
        low = max(float(space.minimum), float(minimum))
        high = min(float(space.maximum), float(maximum))
    except (TypeError, ValueError):
        return
    if high < low:
        low = high = float(minimum)
    space.minimum = low
    space.maximum = high


def _parse_slice_axis(value: Any) -> Optional[int]:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, np.integer)):
        index = int(value)
        return index if 0 <= index <= 2 else None
    if isinstance(value, str):
        name = value.strip().upper()
        if name in _SPATIAL_ROLES:
            return _SPATIAL_ROLES.index(name)
    return None


def _coerce_crop_bounds(raw: Any) -> Optional[list]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, (list, tuple)) or len(raw) != 6:
        return None
    result = []
    for item in raw:
        if isinstance(item, bool):
            return None
        try:
            result.append(int(item))
        except (TypeError, ValueError):
            return None
    return result


def _home_slice_axis(params: Mapping[str, Any]) -> Optional[int]:
    """主页呈现单层切片时返回被塌缩的空间轴下标，否则返回 None。"""
    info = params.get("slice_info")
    if isinstance(info, Mapping) and info.get("axis") is not None:
        axis = _parse_slice_axis(info.get("axis"))
        if axis is not None:
            return axis
    if params.get("slice_axis") is not None:
        axis = _parse_slice_axis(params.get("slice_axis"))
        if axis is not None:
            return axis
    crop = _coerce_crop_bounds(params.get("crop_bounds"))
    if crop is not None:
        collapsed = []
        for index in range(3):
            low, high = crop[2 * index], crop[2 * index + 1]
            low, high = min(low, high), max(low, high)
            if low == high:
                collapsed.append(index)
        return collapsed[0] if len(collapsed) == 1 else None
    regions = params.get("crop_regions")
    if isinstance(regions, (list, tuple)) and regions:
        first = regions[0]
        if isinstance(first, Mapping) and str(first.get("view") or "") == "3d":
            axes = list(first.get("axes") or [])
            bounds = list(first.get("bounds") or [])
            if len(axes) == 3 and len(bounds) == 6:
                flat = [index for index in range(3) if bounds[2 * index] == bounds[2 * index + 1]]
                return flat[0] if len(flat) == 1 else None
    return None


def _home_slice_index(params: Mapping[str, Any], axis_index: int, space: AxisSpace) -> Optional[int]:
    info = params.get("slice_info")
    if isinstance(info, Mapping) and _parse_slice_axis(info.get("axis")) == axis_index:
        if info.get("index") is not None:
            try:
                return int(info.get("index"))
            except (TypeError, ValueError):
                pass
    if params.get("slice_axis") is not None and _parse_slice_axis(params.get("slice_axis")) == axis_index:
        if params.get("slice_index") is not None:
            try:
                return int(params.get("slice_index"))
            except (TypeError, ValueError):
                pass
    crop = _coerce_crop_bounds(params.get("crop_bounds"))
    if crop is not None:
        low, high = crop[2 * axis_index], crop[2 * axis_index + 1]
        low, high = min(low, high), max(low, high)
        if low == high:
            return int(low)
    regions = params.get("crop_regions")
    if isinstance(regions, (list, tuple)) and regions:
        first = regions[0]
        if isinstance(first, Mapping) and str(first.get("view") or "") == "3d":
            bounds = list(first.get("bounds") or [])
            if len(bounds) == 6 and bounds[2 * axis_index] == bounds[2 * axis_index + 1]:
                if space.coords.size:
                    return int(nearest_index(space.coords, float(bounds[2 * axis_index])))
    return None


def _home_time_interval(params: Mapping[str, Any], space: AxisSpace) -> Optional[AxisInterval]:
    coords = space.coords
    if coords.size == 0:
        return None
    interval = None
    frame_raw = params.get("frame_index")
    range_raw = params.get("time_range")
    if frame_raw is not None:
        try:
            index = int(frame_raw)
        except (TypeError, ValueError):
            index = 0
        interval = AxisInterval.from_indices(coords, index, index, locked=True, axis_key="delay")
    elif range_raw is not None:
        if not isinstance(range_raw, (str, bytes)) and isinstance(range_raw, (list, tuple)) and len(range_raw) == 2:
            try:
                low, high = int(range_raw[0]), int(range_raw[1])
            except (TypeError, ValueError):
                low, high = 0, 0
            interval = AxisInterval.from_indices(coords, low, high, axis_key="delay")
            if interval is not None and interval.length == 0.0:
                interval.set_locked(True)
    else:
        state = params.get("time_interval")
        if isinstance(state, Mapping):
            candidate = AxisInterval.from_dict(copy.deepcopy(dict(state)), default_axis_key="delay")
            if candidate is not None and str(candidate.axis_key or "delay") == "delay":
                interval = candidate
        if interval is None:
            interval = AxisInterval.from_indices(coords, 0, 0, locked=True, axis_key="delay")
    if interval is not None:
        interval.set_bounds(space.minimum, space.maximum)
        if interval.length == 0.0:
            interval.set_locked(True)
    return interval


def _home_locator_display(params: Mapping[str, Any]):
    raw = params.get("display_style") if isinstance(params, Mapping) else None
    try:
        style = resolved_display_style(dict(raw)) if isinstance(raw, Mapping) else new_display_style()
    except Exception:
        style = new_display_style()
    try:
        levels = tuple(float(value) for value in style.get("levels", (0.0, 50.0, 100.0)))[:3]
    except (TypeError, ValueError):
        levels = (0.0, 50.0, 100.0)
    if len(levels) != 3:
        levels = (0.0, 50.0, 100.0)
    cmap = str(params.get("colormap") or "magma") if isinstance(params, Mapping) else "magma"
    opacity_mode = str(style.get("opacity_mode") or "linear")
    return (levels, cmap, opacity_mode)


def _home_axis_interval(params: Mapping[str, Any], space: AxisSpace, axis_index: int) -> Optional[AxisInterval]:
    interval = None
    state = params.get("axis_interval")
    if isinstance(state, Mapping):
        candidate = AxisInterval.from_dict(copy.deepcopy(dict(state)), default_axis_key=space.key)
        if candidate is not None and str(candidate.axis_key or space.key) == space.key:
            interval = candidate
    if interval is None:
        index = _home_slice_index(params, axis_index, space)
        if index is not None and space.coords.size:
            index = max(0, min(int(space.coords.size) - 1, int(index)))
            position = float(space.coords[index])
            position = min(max(position, space.minimum), space.maximum)
            interval = AxisInterval(
                space.minimum, space.maximum, low=position, up=position,
                locked=True, axis_key=space.key,
            )
    if interval is None and params.get("low") is not None:
        try:
            low = int(params.get("low"))
            up = int(params.get("up", low))
        except (TypeError, ValueError):
            low = up = 0
        interval = AxisInterval.from_indices(space.coords, low, up, axis_key=space.key)
    if interval is None:
        interval = space.as_interval()
    else:
        interval.set_bounds(space.minimum, space.maximum)
    return interval


def _home_time_write_params(space: AxisSpace, interval: AxisInterval) -> Dict[str, Any]:
    low_idx, up_idx = interval.to_indices(space.coords)
    low_idx, up_idx = int(low_idx), int(up_idx)
    if low_idx == up_idx:
        return {
            "frame_index": low_idx,
            "time_range": None,
            "time_interval": interval.as_dict(),
        }
    return {
        "frame_index": None,
        "time_range": [low_idx, up_idx],
        "time_interval": interval.as_dict(),
    }


def _home_axis_write_params(
    params: Mapping[str, Any],
    space: AxisSpace,
    axis_index: int,
    interval: AxisInterval,
) -> Dict[str, Any]:
    updates: Dict[str, Any] = {
        "axis_interval": interval.as_dict(),
        "axis_key": space.key,
    }
    low_idx = up_idx = mid = 0
    if space.coords.size:
        low_idx, up_idx = interval.to_indices(space.coords)
        low_idx, up_idx = int(low_idx), int(up_idx)
        mid = int(np.clip(nearest_index(space.coords, interval.center), low_idx, up_idx))
        updates.update({"low": low_idx, "up": up_idx, "mid": mid})
    info = params.get("slice_info")
    if isinstance(info, Mapping):
        new_info = copy.deepcopy(dict(info))
        new_info["axis"] = int(axis_index)
        new_info["index"] = int(mid)
        if low_idx != up_idx:
            new_info["range"] = [int(low_idx), int(up_idx)]
            new_info["mode"] = "integral"
        elif "range" in new_info:
            new_info["range"] = [int(low_idx), int(up_idx)]
            if str(new_info.get("mode") or "") == "integral":
                new_info["mode"] = "slice"
        updates["slice_info"] = new_info
    if params.get("slice_axis") is not None:
        updates["slice_axis"] = params.get("slice_axis")
        updates["slice_index"] = int(mid)
    elif params.get("slice_index") is not None:
        updates["slice_index"] = int(mid)
    crop = _coerce_crop_bounds(params.get("crop_bounds"))
    if crop is not None:
        low, high = crop[2 * axis_index], crop[2 * axis_index + 1]
        if min(low, high) == max(low, high):
            crop[2 * axis_index] = int(mid)
            crop[2 * axis_index + 1] = int(mid)
        updates["crop_bounds"] = crop
    return updates


class HomeViewController:
    """主页的三维渲染面由 ``core.canvas`` 宿主，本控制器只保留可迁移的轻量视图状态。"""

    def __init__(self, view_id: str, page: Any, ctx: Any = None) -> None:
        self.view_id = str(view_id or "")
        self.page_id = str(getattr(page, "page_id", "") or "")
        self._ctx = ctx
        self._state: Dict[str, Any] = {"schema_version": 1, "display_state": {}}
        self._focused = False
        self._theme = ""
        self.disposed = 0

    def widget(self) -> Any:
        return None

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return {
            "schema_version": 1,
            "view_id": self.view_id,
            "page_id": self.page_id,
            "display_state": copy.deepcopy(self._state.get("display_state") or {}),
        }

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        if not isinstance(state, Mapping):
            return
        if int(state.get("schema_version", 0) or 0) != 1:
            return
        display_state = state.get("display_state")
        if isinstance(display_state, Mapping):
            self._state["display_state"] = copy.deepcopy(dict(display_state))

    def on_theme_changed(self, theme_name: str) -> None:
        self._theme = str(theme_name or "")

    def on_view_focus_changed(self, focused: bool) -> None:
        self._focused = bool(focused)

    def on_page_updated(self, page: Any) -> None:
        if page is not None:
            self.page_id = str(getattr(page, "page_id", "") or self.page_id)

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed += 1
        self._ctx = None


class HomePageProvider:
    """``ext.page_types`` 贡献项：``builtin:home``。"""

    page_kind = "builtin:home"
    display_name = "主页"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats: tuple = ()

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        raw = init_args.get("params") if isinstance(init_args, Mapping) else {}
        return _normalize_home_params(raw)

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        if cancel is not None:
            checker = getattr(cancel, "raise_if_cancelled", None)
            if callable(checker):
                checker()
        page_id = str(getattr(page, "page_id", "") or "")
        if data is None:
            raise ContractError(ErrorCode.INPUT_UNAVAILABLE, "主页渲染需要 core.data 服务。")
        snapshot = data.capture_view_data(page_id=page_id, scope="displayed_current")
        params = _page_params(page)
        keys = (
            "crop_regions",
            "local_enhancement",
            "display_style",
            "colormap",
            "camera_pose",
            "camera",
            "rotation_deg",
        )
        if not isinstance(snapshot, DataSnapshot) or not any(key in params for key in keys):
            return snapshot
        array = np.asarray(snapshot.array)
        if snapshot.kind is not DataKind.VOLUME_3D or array.ndim != 3:
            metadata = integrate_metadata(params, array.shape, context=None, base=snapshot.metadata)
            return replace(snapshot, metadata=metadata)
        role_coords = _coords_by_role(snapshot.axes)
        full_shape = tuple(int(size) for size in array.shape)
        rotation_angle = float(
            params.get("rotation_deg", getattr(snapshot, "rotation_deg", 0.0)) or 0.0
        )
        rotated = abs(rotation_angle) >= 1e-6
        if rotated:
            array = np.ascontiguousarray(rotate_volume_xy(array, rotation_angle))
        base_context = {
            "view": "3d",
            "data": array,
            "coords": {role: role_coords[role].copy() for role in ("X", "Y", "E")},
            "full_shape": full_shape,
            "data_bounds": (
                0, full_shape[0] - 1, 0, full_shape[1] - 1, 0, full_shape[2] - 1
            ),
            "rotation_angle": rotation_angle,
            "e_flip": bool(getattr(snapshot, "e_flipped", False)),
            "crop_empty": not bool(np.any(np.isfinite(array))) if array.size else True,
        }
        if rotated:
            base_context["spatial_valid_mask"] = np.broadcast_to(
                rotation_valid_mask(full_shape, rotation_angle), full_shape
            ).copy()
            base_context["crop_empty"] = not bool(
                np.any(np.isfinite(array) & base_context["spatial_valid_mask"])
            ) if array.size else True
        regions = list(params.get("crop_regions") or [])
        context = base_context
        data_out = array
        bounds = base_context["data_bounds"]
        if regions:
            replayed = replay_crop_regions(base_context, regions, rotation_angle=rotation_angle)
            if replayed.get("crop_empty"):
                raise ValueError("裁剪范围内没有有效数据。")
            replayed_bounds = tuple(int(v) for v in (replayed.get("data_bounds") or bounds))
            if str(replayed.get("view")) == "3d":
                data_out = np.asarray(replayed["data"])
                bounds = replayed_bounds
                context = dict(replayed)
            else:
                info = dict(replayed.get("slice_info") or {})
                collapsed_axis = int(info.get("axis", 2))
                data_out = np.expand_dims(np.asarray(replayed["data"]), axis=collapsed_axis)
                plot_axes = dict(replayed.get("plot_axes") or {})
                rect = dict(replayed.get("plot_logical_bounds") or {})
                bounds_list = []
                for role_index, role in enumerate(("X", "Y", "E")):
                    if role_index == collapsed_axis:
                        index = int(info.get("index", 0))
                        bounds_list.extend((index, index))
                    else:
                        prefix = "x" if role == plot_axes.get("x_key") else "y"
                        bounds_list.extend((int(rect.get(prefix + "_low", 0)), int(rect.get(prefix + "_up", 0))))
                bounds = tuple(int(v) for v in bounds_list)
                context = dict(base_context, data=data_out, crop_empty=False)
            # 显示页上下文统一采用当前显示域的紧凑坐标与边界，使工具上下文与渲染一致。
            context["coords"] = {
                role: np.array(
                    role_coords[role][bounds[2 * i] : bounds[2 * i + 1] + 1],
                    dtype=np.float64,
                    copy=True,
                )
                for i, role in enumerate(("X", "Y", "E"))
            }
            context["full_shape"] = tuple(int(size) for size in np.asarray(data_out).shape)
            context["data_bounds"] = tuple(
                int(value) for size in np.asarray(data_out).shape for value in (0, size - 1)
            )
        coords_new = {
            role: np.array(
                role_coords[role][bounds[2 * i] : bounds[2 * i + 1] + 1],
                dtype=np.float64,
                copy=True,
            )
            for i, role in enumerate(("X", "Y", "E"))
        }
        new_axes = tuple(
            _axis_with_values(axis, coords_new[_axis_role(axis, index)])
            for index, axis in enumerate(snapshot.axes[:3])
        )
        metadata = integrate_metadata(params, data_out.shape, context=context, base=snapshot.metadata)
        metadata["rotation_deg"] = float(rotation_angle)
        if rotated:
            metadata["rotation_applied"] = True
        return replace(
            snapshot,
            array=np.ascontiguousarray(data_out),
            axes=new_axes,
            rotation_deg=rotation_angle,
            metadata=metadata,
        )

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any) -> HomeViewController:
        return HomeViewController(view_id, page, ctx)

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        if isinstance(provenance, Mapping):
            params = provenance.get("params")
            if isinstance(params, Mapping):
                return copy.deepcopy(dict(params))
        return {}

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        return _normalize_home_params(payload if isinstance(payload, Mapping) else {})

    def interval_binding(self, page: Any, axes: Any, *, kind: str) -> Optional[IntervalBinding]:
        """可选协议：主页的时间轴 / 单层切片轴区间绑定。"""
        params = _page_params(page)
        axes = tuple(axes or ())
        if kind == INTERVAL_KIND_TIME:
            spec = next(
                (axis for axis in axes if str(getattr(axis, "role", "") or "").strip().upper() == "T"),
                None,
            )
            if spec is None:
                return None
            space = _axis_space_from_spec(spec, key="delay")
            interval = _home_time_interval(params, space)
            if interval is None:
                return None

            def write_time(new_interval: AxisInterval, _space: AxisSpace = space) -> Dict[str, Any]:
                return _home_time_write_params(_space, new_interval)

            return IntervalBinding(
                kind=INTERVAL_KIND_TIME,
                space=space,
                interval=interval,
                editable=True,
                write=write_time,
            )
        if kind == INTERVAL_KIND_AXIS:
            axis_index = _home_slice_axis(params)
            if axis_index is None:
                return None
            role = _SPATIAL_ROLES[axis_index]
            spec = next(
                (
                    axis
                    for axis in axes
                    if str(getattr(axis, "role", "") or "").strip().upper() == role
                ),
                None,
            )
            if spec is None:
                return None
            space = _axis_space_from_spec(spec, key=role)
            _apply_axis_domain(space, params)
            interval = _home_axis_interval(params, space, axis_index)
            if interval is None:
                return None

            def write_axis(
                new_interval: AxisInterval,
                _params: Mapping[str, Any] = params,
                _space: AxisSpace = space,
                _axis_index: int = axis_index,
            ) -> Dict[str, Any]:
                return _home_axis_write_params(_params, _space, _axis_index, new_interval)

            return IntervalBinding(
                kind=INTERVAL_KIND_AXIS,
                space=space,
                interval=interval,
                editable=True,
                write=write_axis,
            )
        return None

    def slice_locator_scene(self, page: Any, data: Any) -> Optional[SliceLocatorScene]:
        """可选协议：主页单层切片（3D 裁剪/切片参数塌缩一根轴）的定位器场景。"""

        if data is None:
            return None
        params = _page_params(page)
        axis_index = _home_slice_axis(params)
        if axis_index is None:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        try:
            snapshot = data.capture_view_data(page_id=page_id, scope="displayed_current")
        except Exception:
            return None
        if not isinstance(snapshot, DataSnapshot) or snapshot.kind is not DataKind.VOLUME_3D:
            return None
        array = np.asarray(snapshot.array)
        if array.ndim != 3 or array.size == 0:
            return None
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 3:
            return None
        role = _SPATIAL_ROLES[axis_index]
        spec = None
        for index, axis in enumerate(axes[:3]):
            if _axis_role(axis, index) == role:
                spec = axis
                break
        if spec is None:
            return None
        space = _axis_space_from_spec(spec, key=role)
        _apply_axis_domain(space, params)
        if space.coords.size == 0:
            return None
        interval = _home_axis_interval(params, space, axis_index)
        if interval is None:
            return None
        rotation_value = params.get(
            "rotation_deg", getattr(snapshot, "rotation_deg", 0.0)
        )
        try:
            rotation_angle = float(rotation_value or 0.0)
        except (TypeError, ValueError):
            rotation_angle = 0.0
        volume = np.array(array, dtype=np.float32, copy=True)
        if abs(rotation_angle) >= 1e-6:
            volume = rotate_volume_xy(volume, rotation_angle)
        data_key = (
            page_id,
            str(getattr(page, "source_id", "") or ""),
            int(getattr(snapshot, "data_generation", 0) or 0),
            tuple(int(size) for size in volume.shape),
            int(axis_index),
            repr(params.get("crop_regions") or ()),
            repr(params.get("crop_bounds")),
            round(float(rotation_angle), 6),
        )
        return SliceLocatorScene(
            page_id=page_id,
            axis=int(axis_index),
            space=space,
            interval=interval,
            volume=volume,
            display=_home_locator_display(params),
            include_zero=False,
            flip_desired=bool(
                params.get("e_flipped", False) or getattr(snapshot, "e_flipped", False)
            ),
            exact=True,
            data_key=data_key,
        )

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT,
            f"主页暂不支持导出格式：{format_id!r}",
        )


__all__ = ["HomePageProvider", "HomeViewController"]
