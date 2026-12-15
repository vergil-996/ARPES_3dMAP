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

    def export_payload(self, page: Any, format_id: str, data: Any) -> ExportPayload:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT,
            f"主页暂不支持导出格式：{format_id!r}",
        )


__all__ = ["HomePageProvider", "HomeViewController"]
