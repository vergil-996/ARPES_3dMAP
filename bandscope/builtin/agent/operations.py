# -*- coding: utf-8 -*-
"""专用分析与观察工具（等价的 2.0 契约实现）。

旧实现在 `app/agent_operations.py` / `agent_analysis.py` / `agent_controls.py` /
`agent_volume.py` / `rendering/agent_plot.py` 中直接反射主窗口和控件树；本模块全部改为：

- 快照只从 `core.canvas.capture_view_snapshot` 获取（未渲染时回退
  `core.data.capture_view_data`）；
- 选区经外壳命令 `builtin.crop_selection:list_selections`（或页面参数）读取；
- 结果页经 `core.workspace.create_page` 创建（`builtin:edc_curve` / `builtin:slice_dos` /
  `builtin:generic_map2d`），参数写回页面参数；
- 控件目录不遍历宿主控件树：主控件由当前页面参数生成，`operate_control` 经
  `workspace.update_page_params(..., recompute=True)` 写回；画布工具经
  `canvas.activate_tool`，插件工具经运行时分发。
"""
from __future__ import annotations

import json
import time
import uuid
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from scipy.ndimage import rotate as _ndimage_rotate

from bandscope.core.crop_model import (
    CropSelection,
    apply_crop_regions,
    index_interval,
    selection_grid_mask,
)
from bandscope.core.rotation_geometry import xy_canvas_mask

from .plot import (
    Panel,
    PLANE_NORMAL,
    SPATIAL_KEYS,
    kind_value,
    render_snapshot_plot,
    snapshot_coords,
)
from .recovery import fingerprint
from .tools import Rejected, failure, invalid


# --------------------------------------------------------------------------- 通用 Agent


def _receipt_dict(receipt: Any) -> Dict[str, Any]:
    if receipt is None:
        return {"ok": False, "code": "input_unavailable", "message": "操作未执行。"}
    if isinstance(receipt, Mapping):
        return dict(receipt)
    if hasattr(receipt, "to_dict"):
        try:
            return dict(receipt.to_dict())
        except Exception:
            pass
    return {
        "ok": bool(getattr(receipt, "ok", False)),
        "code": str(getattr(receipt, "code", "")),
        "message": str(getattr(receipt, "message", "")),
        "page_id": getattr(receipt, "page_id", None),
        "source_id": getattr(receipt, "source_id", None),
    }


def _page_params(page: Any) -> Dict[str, Any]:
    provenance = getattr(page, "provenance", None)
    if isinstance(provenance, Mapping):
        params = provenance.get("params")
        if isinstance(params, Mapping):
            return dict(params)
    return {}


def _current_display(runtime: Any) -> Optional[Dict[str, Any]]:
    workspace = runtime.workspace
    if workspace is None:
        return None
    try:
        page = workspace.active_page()
    except Exception:
        page = None
    if page is None:
        return None
    return {"source_id": getattr(page, "source_id", None), "page_id": getattr(page, "page_id", None)}


def _target(runtime: Any, session: Any, args: Mapping[str, Any]) -> Tuple[Any, str, str, str]:
    workspace = runtime.workspace
    if workspace is None:
        raise Rejected("input_unavailable", message="工作区服务不可用。")
    page_id = str(args.get("page_id") or "").strip()
    if not page_id and session is not None and isinstance(getattr(session, "target", None), Mapping):
        page_id = str(session.target.get("page_id") or "").strip()
    if not page_id:
        display = _current_display(runtime)
        if display:
            page_id = str(display.get("page_id") or "")
    if not page_id:
        raise Rejected("page_not_found", message="当前没有可操作的页面。")
    page = workspace.get_page(page_id)
    if page is None:
        raise Rejected("page_not_found", message=f"找不到页面 {page_id}。")
    source_id = str(getattr(page, "source_id", None) or "")
    requested_source = str(args.get("source_id") or "").strip()
    if requested_source and requested_source != source_id:
        raise Rejected("page_not_found", message="目标页面不属于指定数据源。")
    if source_id:
        try:
            source_ids = {str(getattr(item, "source_id", "")) for item in (workspace.list_sources() or ())}
        except Exception:
            source_ids = set()
        if source_ids and source_id not in source_ids:
            raise Rejected("not_authorized", message="目标数据源未授权。")
    try:
        if hasattr(runtime, "page_revision"):
            revision = runtime.page_revision(page_id)
        else:
            from .target import revision_of

            revision = revision_of(workspace, page_id)
    except Exception:
        revision = str(getattr(page, "state_version", ""))
    return page, source_id, page_id, str(revision)


def _check_revision(expected: Any, actual: str) -> None:
    if expected and str(expected) != str(actual):
        raise Rejected(
            "stale_target", reason="revision_changed", field="revision", executed=False,
            next_action="请对同一页面调用 describe_page 获取新的 revision，核对后只重试该步骤，不要沿用旧 revision。",
        )


def _snapshot(runtime: Any, page_id: str) -> Any:
    snapshot, _view_id = runtime._snapshot_for_page(page_id)
    if snapshot is None:
        raise Rejected("input_unavailable", message="无法取得页面数据快照（页面可能尚未渲染）。")
    return snapshot


def _find_view_id(runtime: Any, page_id: str) -> Optional[str]:
    views = runtime._page_views(page_id)
    if views:
        return str(getattr(views[0], "view_id", "") or "")
    try:
        active = runtime.workspace.active_view() if runtime.workspace is not None else None
    except Exception:
        active = None
    if active is not None and str(getattr(active, "page_id", "")) == str(page_id):
        return str(getattr(active, "view_id", ""))
    return None


def _idempotent(runtime: Any, request_id: Any, args: Mapping[str, Any], fn: Any) -> Dict[str, Any]:
    key = str(request_id or "").strip()
    if not key:
        return fn()
    try:
        digest = fingerprint(dict(args))
    except Exception:
        digest = str(args)
    cache = getattr(runtime, "_request_cache", None)
    if cache is None:
        cache = {}
        runtime._request_cache = cache
    cached = cache.get(key)
    if cached is not None:
        if cached[0] != digest:
            return failure(
                "request_conflict",
                message="request_id 已用于参数不同的另一次操作；请换用新的 request_id。",
                executed=False,
            )
        return dict(cached[1])
    result = fn()
    if result.get("ok"):
        cache[key] = (digest, dict(result))
    return result


def _finite(value: np.ndarray) -> np.ndarray:
    arr = np.asarray(value, dtype=np.float64)
    return arr[np.isfinite(arr)]


def _axis_label(axis: Any, role: str) -> str:
    label = str(getattr(axis, "label", "") or "").strip()
    unit = str(getattr(axis, "unit", "") or "").strip()
    if label and unit:
        return f"{label} ({unit})"
    return label or unit or role


# --------------------------------------------------------------------------- 快照规范化与选取


def _axis_role(axis: Any, fallback: str) -> str:
    role = str(getattr(axis, "role", "") or "").strip().upper()
    return role if role in SPATIAL_KEYS else fallback


def _canonical(snapshot: Any) -> Tuple[np.ndarray, List[Tuple[str, np.ndarray]], Dict[str, Any]]:
    """Return (data canonical, ordered (role, values) by array dim, axis metadata)."""
    arr = np.asarray(getattr(snapshot, "array", np.asarray([])), dtype=np.float64)
    kind = kind_value(snapshot)
    axes = list(getattr(snapshot, "axes", ()) or ())
    meta: Dict[str, Any] = {}
    if kind == "1d":
        if arr.ndim != 1:
            arr = arr.reshape(-1)
        axis = axes[0] if axes else None
        role = _axis_role(axis, "E")
        values = (np.asarray(getattr(axis, "values", np.arange(arr.size)), dtype=np.float64).reshape(-1)
                  if axis is not None else np.arange(arr.size, dtype=np.float64))
        if values.size != arr.size:
            values = np.arange(arr.size, dtype=np.float64)
        meta[role] = {"label": _axis_label(axis, role) if axis is not None else role,
                      "unit": str(getattr(axis, "unit", "") or "") if axis is not None else ""}
        if role != "E":
            meta.setdefault("E", {"label": "E", "unit": ""})
        return arr, [(role, values)], meta
    if kind == "2d":
        if arr.ndim != 2:
            raise Rejected("input_unavailable", reason="rank_mismatch")
        x_axis = axes[0] if len(axes) > 0 else None
        y_axis = axes[1] if len(axes) > 1 else None
        x_roles = _axis_role(x_axis, "X")
        y_roles = _axis_role(y_axis, "Y")
        if x_roles == y_roles:
            x_roles, y_roles = "X", "Y"
        roles = [x_roles, y_roles]
        x_values = np.asarray(getattr(x_axis, "values", np.arange(arr.shape[1])), dtype=np.float64).reshape(-1)
        y_values = np.asarray(getattr(y_axis, "values", np.arange(arr.shape[0])), dtype=np.float64).reshape(-1)
        data = np.ascontiguousarray(arr.T, dtype=np.float64)
        if data.shape != (x_values.size, y_values.size):
            x_values = np.arange(data.shape[0], dtype=np.float64)
            y_values = np.arange(data.shape[1], dtype=np.float64)
        ordered: List[Tuple[str, np.ndarray]] = [(roles[0], x_values), (roles[1], y_values)]
        order = sorted(range(2), key=lambda index: SPATIAL_KEYS.index(ordered[index][0]))
        if order != [0, 1]:
            data = np.ascontiguousarray(np.transpose(data, order), dtype=np.float64)
            ordered = [ordered[index] for index in order]
        for role, _values in ordered:
            axis = x_axis if role == roles[0] else y_axis
            meta[role] = {
                "label": _axis_label(axis, role) if axis is not None else role,
                "unit": str(getattr(axis, "unit", "") or "") if axis is not None else "",
            }
        return data, ordered, meta
    if arr.ndim == 4:
        frame_index = getattr(snapshot, "frame_index", None)
        index = int(frame_index) if isinstance(frame_index, int) and 0 <= frame_index < arr.shape[3] else 0
        arr = arr[..., index]
    if arr.ndim != 3:
        raise Rejected("input_unavailable", reason="rank_mismatch")
    by_role: Dict[str, Tuple[int, np.ndarray, Any]] = {}
    for index, axis in enumerate(axes[:3]):
        role = str(getattr(axis, "role", "") or "").strip().upper()
        if role not in SPATIAL_KEYS:
            role = SPATIAL_KEYS[index]
        values = np.asarray(getattr(axis, "values", np.arange(arr.shape[index])), dtype=np.float64).reshape(-1)
        by_role.setdefault(role, (index, values, axis))
    for index, role in enumerate(SPATIAL_KEYS):
        if role not in by_role:
            by_role[role] = (index, np.arange(arr.shape[index], dtype=np.float64), None)
    dims = [by_role[role][0] for role in SPATIAL_KEYS]
    if sorted(dims) == [0, 1, 2] and dims != [0, 1, 2]:
        arr = np.transpose(arr, dims)
    ordered: List[Tuple[str, np.ndarray]] = []
    for role in SPATIAL_KEYS:
        _dim, values, axis = by_role[role]
        if values.size != arr.shape[len(ordered)]:
            values = np.arange(arr.shape[len(ordered)], dtype=np.float64)
        ordered.append((role, values))
        meta[role] = {"label": _axis_label(axis, role) if axis is not None else role,
                      "unit": str(getattr(axis, "unit", "") or "") if axis is not None else ""}
    return arr, ordered, meta


def _page_params_of(page: Any) -> Dict[str, Any]:
    return _page_params(page)


def _authoritative_rotation(snapshot: Any, params: Mapping[str, Any]) -> float:
    metadata = getattr(snapshot, "metadata", None)
    candidates = [
        params.get("rotation_deg") if isinstance(params, Mapping) else None,
        getattr(snapshot, "rotation_deg", None),
        metadata.get("rotation_deg") if isinstance(metadata, Mapping) else None,
    ]
    for raw in candidates:
        if raw is None or isinstance(raw, bool):
            continue
        try:
            angle = float(raw or 0.0)
        except (TypeError, ValueError):
            continue
        if np.isfinite(angle):
            return angle
    return 0.0


def _parse_crop_regions(params: Mapping[str, Any]) -> List[CropSelection]:
    raw = params.get("crop_regions") if isinstance(params, Mapping) else None
    if not isinstance(raw, (list, tuple)):
        return []
    boxes: List[CropSelection] = []
    for item in raw:
        try:
            box = item if isinstance(item, CropSelection) else CropSelection.from_dict(item)
        except Exception:
            continue
        if isinstance(box, CropSelection):
            boxes.append(box)
    return boxes


def _replay_page_view(snapshot: Any, page: Any) -> Tuple[Any, List[Tuple[str, np.ndarray]], Dict[str, Any], float]:
    """Replay page crop_regions and rotation_deg on the captured snapshot.

    Returns (effective snapshot for plot/measure, ordered axis values, axis metadata,
    applied rotation). When the page has neither crop regions nor a nonzero rotation,
    the original snapshot is returned untouched so existing behaviour is unchanged.
    """
    data, ordered, meta = _canonical(snapshot)
    params = dict(page) if isinstance(page, Mapping) else _page_params(page)
    rotation = _authoritative_rotation(snapshot, params)
    roles = [role for role, _values in ordered]
    changed = False
    metadata = getattr(snapshot, "metadata", None)
    rotation_applied = bool(isinstance(metadata, Mapping) and metadata.get("rotation_applied"))

    if (abs(rotation) >= 1e-6 and "X" in roles and "Y" in roles and data.ndim >= 2
            and not rotation_applied):
        try:
            x_index, y_index = roles.index("X"), roles.index("Y")
            if (x_index, y_index) == (0, 1):
                source = np.asarray(data, dtype=np.float32)
                filled = np.where(np.isfinite(source), source, 0.0).astype(np.float32)
                rotated = _ndimage_rotate(filled, rotation, axes=(0, 1), reshape=False,
                                          order=1, mode="constant", cval=0.0).astype(np.float64)
                border = np.asarray(xy_canvas_mask((source.shape[0], source.shape[1]), rotation), dtype=bool)
                if source.ndim > 2:
                    border = np.broadcast_to(border[..., None], source.shape).copy()
                finite = np.isfinite(source)
                if not bool(finite.all()):
                    rotated_finite = _ndimage_rotate(finite.astype(np.float32), rotation, axes=(0, 1),
                                                     reshape=False, order=0, mode="constant", cval=0.0)
                    border &= rotated_finite > 0.5
                data = np.where(border, rotated, np.nan)
                changed = True
        except Exception:
            data = np.asarray(data, dtype=np.float64)
            changed = False

    boxes = _parse_crop_regions(params)
    if boxes:
        values = {role: vals for role, vals in ordered}
        try:
            if data.ndim == 3 and roles == list(SPATIAL_KEYS):
                context: Dict[str, Any] = {
                    "view": "3d",
                    "data": data,
                    "coords": {role: np.asarray(values[role], dtype=np.float64) for role in SPATIAL_KEYS},
                    "full_shape": tuple(int(size) for size in data.shape),
                    "rotation_angle": rotation,
                }
                result = apply_crop_regions(context, boxes, rotation_angle=rotation)
                if result.get("crop_empty") or result.get("view") != "3d":
                    raise Rejected("empty_source", message="页面裁剪后没有可测量的三维数据。")
                data = np.asarray(result.get("data"), dtype=np.float64)
                bounds = result.get("data_bounds")
                if not isinstance(bounds, (list, tuple)) or len(bounds) != 6:
                    bounds = tuple(v for size in data.shape for v in (0, size - 1))
                fresh: List[Tuple[str, np.ndarray]] = []
                original = {role: vals for role, vals in ordered}
                for index, role in enumerate(roles):
                    low, high = int(bounds[2 * index]), int(bounds[2 * index + 1])
                    fresh.append((role, np.asarray(original[role][low:high + 1], dtype=np.float64)))
                ordered = fresh
                changed = True
            elif data.ndim == 2 and len(roles) == 2:
                missing = next((role for role in SPATIAL_KEYS if role not in roles), "E")
                full_shape = tuple(int(data.shape[roles.index(role)]) if role in roles else 1
                                   for role in SPATIAL_KEYS)
                coords_full = {
                    role: (np.asarray(values[role], dtype=np.float64) if role in roles
                           else np.asarray([0.0], dtype=np.float64))
                    for role in SPATIAL_KEYS
                }
                context = {
                    "view": "2d",
                    "data": data,
                    "coords": coords_full,
                    "full_shape": full_shape,
                    "rotation_angle": rotation,
                    "plot_axes": {
                        "x_key": roles[0], "y_key": roles[1],
                        "x_label": SPATIAL_KEYS[SPATIAL_KEYS.index(roles[0])],
                        "y_label": SPATIAL_KEYS[SPATIAL_KEYS.index(roles[1])],
                    },
                    "plot_logical_bounds": {
                        "x_low": 0, "x_up": int(data.shape[0] - 1),
                        "y_low": 0, "y_up": int(data.shape[1] - 1),
                    },
                    "slice_info": {"axis": SPATIAL_KEYS.index(missing), "index": 0},
                }
                result = apply_crop_regions(context, boxes, rotation_angle=rotation)
                if result.get("crop_empty") or result.get("view") != "2d":
                    raise Rejected("empty_source", message="页面裁剪后没有可测量的二维数据。")
                rect = result.get("plot_logical_bounds") or context["plot_logical_bounds"]
                keys = result.get("plot_axes") or context["plot_axes"]
                data = np.asarray(result.get("data"), dtype=np.float64)
                bounds_by_key = {
                    keys.get("x_key"): (int(rect.get("x_low", 0)), int(rect.get("x_up", data.shape[0] - 1))),
                    keys.get("y_key"): (int(rect.get("y_low", 0)), int(rect.get("y_up", data.shape[1] - 1))),
                }
                fresh = []
                for role in roles:
                    low, high = bounds_by_key.get(role, (0, values[role].size - 1))
                    high = max(low, high)
                    fresh.append((role, np.asarray(values[role][low:high + 1], dtype=np.float64)))
                if fresh[0][1].size != data.shape[0] or fresh[1][1].size != data.shape[1]:
                    fresh = [
                        (roles[0], np.arange(data.shape[0], dtype=np.float64)),
                        (roles[1], np.arange(data.shape[1], dtype=np.float64)),
                    ]
                ordered = fresh
                changed = True
        except Rejected:
            raise
        except Exception as exc:
            raise Rejected("input_unavailable", reason="crop_replay_failed",
                           message="页面选区裁剪无法重放：" + str(exc)[:160])

    if not changed:
        return snapshot, ordered, meta, rotation

    role_axes = []
    for role, vals in ordered:
        info = meta.get(role, {})
        role_axes.append(SimpleNamespace(
            role=role,
            label=info.get("label", role),
            unit=info.get("unit", ""),
            values=np.asarray(vals, dtype=np.float64),
        ))
    if data.ndim == 2:
        synthetic_axes = tuple(role_axes[:2])
        synthetic_array = np.ascontiguousarray(np.asarray(data, dtype=np.float64).T)
        kind = "2d"
    elif data.ndim == 3:
        synthetic_axes = tuple(role_axes[:3])
        synthetic_array = np.ascontiguousarray(np.asarray(data, dtype=np.float64))
        kind = "3d"
    else:
        synthetic_axes = tuple(role_axes[:1])
        synthetic_array = np.ascontiguousarray(np.asarray(data, dtype=np.float64))
        kind = "1d"
    original_metadata = getattr(snapshot, "metadata", None)
    synthetic = SimpleNamespace(
        scope=getattr(snapshot, "scope", None),
        kind=kind,
        source_id=getattr(snapshot, "source_id", ""),
        array=synthetic_array,
        axes=synthetic_axes,
        data_generation=getattr(snapshot, "data_generation", 0),
        page_id=getattr(snapshot, "page_id", None),
        view_id=getattr(snapshot, "view_id", None),
        scan=getattr(snapshot, "scan", None),
        frame_index=getattr(snapshot, "frame_index", None),
        time_interval=getattr(snapshot, "time_interval", None),
        rotation_deg=float(rotation),
        e_flipped=bool(getattr(snapshot, "e_flipped", False)),
        z_rotated=bool(getattr(snapshot, "z_rotated", False)),
        mask=None,
        metadata=dict(original_metadata) if isinstance(original_metadata, Mapping) else {},
        block_source=getattr(snapshot, "block_source", None),
    )
    return synthetic, ordered, meta, rotation



def _range_keep(values: np.ndarray, bounds: Sequence[float], units: str) -> np.ndarray:
    if not isinstance(bounds, (list, tuple)) or len(bounds) != 2:
        raise invalid("ranges", "[下限, 上限]")
    low, high = sorted((float(bounds[0]), float(bounds[1])))
    if units == "physical":
        return (values >= low) & (values <= high)
    start = int(np.ceil(low))
    stop = int(np.floor(high))
    indices = np.arange(values.size)
    return (indices >= start) & (indices <= stop)


def _selection_mask(data: np.ndarray, roles: List[str], values: Dict[str, np.ndarray],
                    args: Mapping[str, Any], *, default_roi: Tuple[str, ...] = ("X", "Y")) -> np.ndarray:
    units = str(args.get("units") or "index")
    keep = [np.ones(data.shape[index], dtype=bool) for index in range(data.ndim)]
    ranges = args.get("ranges")
    boxes = args.get("boxes")
    roi_axes = args.get("roi_axes") or [key for key in default_roi if key in roles]
    if boxes:
        if len(roi_axes) != 2 or roi_axes[0] not in roles or roi_axes[1] not in roles or roi_axes[0] == roi_axes[1]:
            raise invalid("roi_axes", "两个不同的可用轴")
        for role in roi_axes:
            keep[roles.index(role)][:] = True
    if isinstance(ranges, Mapping):
        replaced = set(roi_axes) if boxes else set()
        for role, bounds in ranges.items():
            if role not in roles:
                raise invalid("ranges", f"当前快照不含轴 {role}")
            if role in replaced:
                continue
            keep[roles.index(role)] &= _range_keep(values[role], bounds, units)
    mask = np.ones(data.shape, dtype=bool)
    for dim, keep_dim in enumerate(keep):
        shape = [1] * data.ndim
        shape[dim] = keep_dim.size
        mask &= keep_dim.reshape(shape)
    if boxes:
        if not isinstance(boxes, (list, tuple)) or not 1 <= len(boxes) <= 16:
            raise invalid("boxes", "1–16 个盒框")
        da, db = roles.index(roi_axes[0]), roles.index(roi_axes[1])
        va, vb = values[roi_axes[0]], values[roi_axes[1]]
        region = np.zeros((va.size, vb.size), dtype=bool)
        for box in boxes:
            if not isinstance(box, (list, tuple)) or len(box) != 4:
                raise invalid("boxes", "[A下限,A上限,B下限,B上限]")
            ka = _range_keep(va, [box[0], box[1]], units)
            kb = _range_keep(vb, [box[2], box[3]], units)
            region |= ka[:, None] & kb[None, :]
        shape = [1] * data.ndim
        shape[da] = va.size
        shape[db] = vb.size
        mask &= (region if da < db else region.T).reshape(shape)
    return mask


def _summary(value: np.ndarray) -> Dict[str, Any]:
    finite = _finite(value)
    if finite.size == 0:
        return {"total": None, "mean": None, "count": 0, "minimum": None, "maximum": None}
    return {
        "total": float(finite.sum(dtype=np.float64)),
        "mean": float(finite.mean(dtype=np.float64)),
        "count": int(finite.size),
        "minimum": float(finite.min()),
        "maximum": float(finite.max()),
    }


# --------------------------------------------------------------------------- observe_plot


def _plot_reference(runtime: Any, image_id: str, page_id: str, revision: str) -> Dict[str, Any]:
    refs = getattr(runtime, "_plot_refs", {}) or {}
    reference = refs.get(image_id)
    if reference is None:
        raise Rejected("stale_target", reason="image_expired", field="image_id", executed=False,
                       next_action="图片引用已失效：请重新调用 observe_plot 取图，再按新 image_id 复看。")
    if str(reference.get("page_id") or "") != str(page_id) or str(reference.get("revision") or "") != str(revision):
        raise Rejected("stale_target", reason="image_expired", field="image_id", executed=False,
                       next_action="原图面板与当前页面版本不匹配：请重新调用 describe_page 核对原页，"
                                   "并按新的 image_id 重新取图，只重试该步骤。")
    return reference


def observe_plot(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    snapshot = _snapshot(runtime, page_id)
    snapshot, _ordered, _meta, _rotation = _replay_page_view(snapshot, page)
    if args.get("flip") is None:
        flip = bool(getattr(snapshot, "e_flipped", False))
    else:
        flip = bool(args.get("flip"))
    previous = None
    if args.get("image_id"):
        reference = _plot_reference(runtime, str(args["image_id"]), page_id, revision)
        panels_list = list(reference.get("panels") or ())
        if not panels_list:
            raise Rejected("unsupported_page_kind", message="该结果图不支持区域复看。")
        number = int(args.get("panel") or (1 if len(panels_list) == 1 else 0))
        if not 1 <= number <= len(panels_list):
            raise invalid("panel", f"指定原图面板编号 1–{len(panels_list)}")
        previous = panels_list[number - 1]
        args = dict(args, region=args.get("region"))
    overlay_boxes: List[Dict[str, Any]] = []
    if args.get("show_selections") or args.get("include_draft_selections"):
        if args.get("show_selections", True):
            for entry in _selection_entries(runtime, page_id, _page_params(page)):
                sel = entry.get("selection") if isinstance(entry.get("selection"), Mapping) else {}
                if sel.get("axes") and sel.get("bounds"):
                    overlay_boxes.append({
                        "selection_id": entry.get("selection_id"),
                        "label": entry.get("label") or f"Z{entry.get('selection_id')}",
                        "axes": list(sel.get("axes") or ()),
                        "bounds": list(sel.get("bounds") or ()),
                        "draft": False,
                    })
        if args.get("include_draft_selections") and getattr(runtime, "shell", None) is not None:
            try:
                draft_receipt = runtime.shell.execute_command(
                    "builtin.crop_selection:draft_selections", op="list", page_id=page_id
                )
                body = _receipt_dict(getattr(draft_receipt, "result", None))
                for item in (body.get("entries") or ()):
                    sel = item.get("selection") if isinstance(item.get("selection"), Mapping) else {}
                    if sel.get("axes") and sel.get("bounds"):
                        overlay_boxes.append({
                            "selection_id": item.get("selection_id"),
                            "label": item.get("label") or f"D{item.get('selection_id')}",
                            "axes": list(sel.get("axes") or ()),
                            "bounds": list(sel.get("bounds") or ()),
                            "draft": True,
                        })
            except Exception:
                pass
    png, panels, metadata = render_snapshot_plot(
        snapshot,
        title=str(getattr(page, "title", "") or ""),
        args=args,
        previous=previous,
        flip=flip,
        overlay_boxes=overlay_boxes or None,
    )
    image_id = "img-" + uuid.uuid4().hex[:16]
    runtime._images[image_id] = png
    runtime._plot_refs[image_id] = {
        "image_id": image_id,
        "page_id": page_id,
        "source_id": source_id,
        "revision": revision,
        "panels": tuple(panels),
        "created": time.time(),
    }
    payload = {
        "ok": True,
        "image_id": image_id,
        "source_id": source_id,
        "page_id": page_id,
        "revision": revision,
        "bytes": len(png),
        **metadata,
    }
    region = metadata.get("region")
    if isinstance(region, Mapping):
        payload["region"] = region
        if region.get("bounds") is not None:
            payload["bounds"] = region["bounds"]
    return payload


# --------------------------------------------------------------------------- measure


def _projection_peaks(masked, roles, values, axis, args):
    axis_index = roles.index(axis)
    other_indices = tuple(i for i in range(masked.ndim) if i != axis_index)
    desired = args.get("extrema") or "max"
    valid_any = np.any(np.isfinite(masked), axis=axis_index)
    summed = np.nansum(masked, axis=axis_index, dtype=np.float64)
    projection = np.where(valid_any, summed, np.nan)
    remaining_roles = [roles[i] for i in other_indices]
    if projection.ndim not in (1, 2):
        raise Rejected("unsupported_page_kind", message="寻峰需要一维或二维投影。")
    # Compare against finite neighbours only. Stable index tie-breaking matches the old list sort.
    score = projection if desired == "max" else -projection
    score = np.where(np.isfinite(score), score, -np.inf)
    padded = np.pad(score, 1, constant_values=-np.inf)
    maxima = np.isfinite(score)
    for offset in np.ndindex(*(3,) * score.ndim):
        window = tuple(slice(i, i + size) for i, size in zip(offset, score.shape))
        maxima &= score >= padded[window]
    candidates = np.flatnonzero(maxima)
    order = np.argsort(projection.flat[candidates], kind="stable")
    if desired == "max":
        order = order[::-1]
    distance = args.get("min_distance", 1)
    accepted = []
    peaks = []
    for position in candidates[order]:
        point = tuple(map(int, np.unravel_index(position, score.shape)))
        if distance > 1 and any(sum((a - b) ** 2 for a, b in zip(point, prev)) < distance ** 2
                                for prev in accepted):
            continue
        accepted.append(point)
        indices = dict(zip(remaining_roles, point))
        peaks.append({"value": float(projection[point]), "indices": indices,
                      "coordinates": {role: float(values[role][i]) for role, i in indices.items()}})
        if len(peaks) == 12:
            break
    return peaks


def _grouped_peaks(data, roles, values, axis, args, mask):
    """Return independent peaks in original grid coordinates, one row per ROI/layer."""
    boxes = args.get("boxes") or [None]
    layers = args.get("layers") or [None]
    if len(boxes) * len(layers) > 64:
        raise invalid("grouped", "每次最多 64 个区域与层号组合")
    rows, locations = [], {}
    dim = roles.index(axis)
    for number, box in enumerate(boxes, 1):
        region = mask if box is None else _selection_mask(data, roles, values, dict(args, boxes=[box]))
        for layer in layers:
            selection = [slice(None)] * data.ndim
            if layer is not None:
                selection[dim] = slice(layer, layer + 1)
            window = tuple(selection)
            keep = region[window]
            coords = {}
            for index, role in enumerate(roles):
                occupied = np.any(keep, axis=tuple(i for i in range(data.ndim) if i != index))
                samples = values[role][selection[index]][occupied]
                if samples.size:
                    coords[role] = [float(samples.min()), float(samples.max())]
            masked = np.where(keep, data[window], np.nan)
            peaks = _projection_peaks(masked, roles, values, axis, args)
            for peak in peaks:
                key = tuple(peak["indices"].items())
                peak["position_id"] = locations.setdefault(key, len(locations) + 1)
            rows.append({"box": number if box is not None else None, "layer": layer,
                         "coordinate_ranges": coords, "peaks": peaks})
    return rows


def measure(runtime: Any, session: Any, args: Mapping[str, Any], *, captured=None) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    operation = str(args.get("operation") or "")
    if operation not in ("stats", "profile", "peaks", "map", "scan"):
        raise invalid("operation", "stats / profile / peaks / map / scan")
    if args.get("image_id"):
        if args.get("boxes") or args.get("units", "index") != "index":
            raise invalid("image_id", "图上标记不能与物理坐标或 boxes 混用")
        reference = _plot_reference(runtime, str(args["image_id"]), page_id, revision)
        panels_list = list(reference.get("panels") or ())
        if not panels_list:
            raise Rejected("unsupported_page_kind", message="该图不支持图上定位测量。")
        number = int(args.get("panel") or (1 if len(panels_list) == 1 else 0))
        if not 1 <= number <= len(panels_list):
            raise invalid("panel", f"指定原图面板编号 1–{len(panels_list)}")
        panel = panels_list[number - 1]
        if len(args.get("region") or ()) not in (2, 4):
            raise invalid("region", "[u,v] 或 [左,上,右,下]")
        snapshot = captured if captured is not None else _snapshot(runtime, page_id)
        snapshot, _ordered, _meta, _rotation = _replay_page_view(snapshot, page)
        coords = snapshot_coords(snapshot)
        selected = panel.locate(coords, args["region"])
        # 图上定位以面板两轴索引范围为准，限制在当前面板窗口内。
        ranges = dict(args.get("ranges") or {})
        ranges[panel.axes[0]] = [selected[0][0], selected[0][1]]
        ranges[panel.axes[1]] = [selected[1][0], selected[1][1]]
        args = dict(args, ranges=ranges, units="index")
        args.pop("boxes", None)

    if operation == "scan":
        data_4d = None
        scan_values = None
        raw_snapshot = None
        try:
            if runtime.data is not None:
                raw_snapshot = runtime.data.capture_view_data(page_id=page_id, scope="source_raw")
        except Exception:
            raw_snapshot = None
        snapshot = raw_snapshot if raw_snapshot is not None else _snapshot(runtime, page_id)
        scan = getattr(snapshot, "scan", None)
        if scan is not None:
            scan_values = np.asarray(getattr(scan, "values", np.asarray([])), dtype=np.float64).reshape(-1)
        raw_array = np.asarray(getattr(snapshot, "array", np.asarray([])), dtype=np.float64)
        if scan_values is None or scan_values.size == 0:
            raise Rejected("no_scan", message="当前页面没有可用的扫描轴。")
        if raw_array.ndim != 4:
            raise Rejected("no_scan", message="扫描积分需要完整 4D 帧序列。")
        if args.get("axis") is not None:
            raise invalid("axis", "stats 和 scan 请省略 axis")
        if args.get("border") is not None:
            raise invalid("border", "背景对照请另用 stats 试算")
        axes = list(getattr(snapshot, "axes", ()) or ())
        by_role: Dict[str, Tuple[int, np.ndarray]] = {}
        for index, axis in enumerate(axes[:3]):
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in SPATIAL_KEYS:
                role = SPATIAL_KEYS[index]
            values = np.asarray(getattr(axis, "values", np.arange(raw_array.shape[index])), dtype=np.float64).reshape(-1)
            by_role.setdefault(role, (index, values))
        roles = []
        dims = []
        vals = {}
        for role in SPATIAL_KEYS:
            if role not in by_role:
                raise Rejected("input_unavailable", reason="missing_axis", message="扫描数据缺少空间轴。")
            dim, values = by_role[role]
            dims.append(dim)
            roles.append(role)
            vals[role] = values
        if sorted(dims) == [0, 1, 2] and dims != [0, 1, 2]:
            raw_array = np.transpose(raw_array, dims + [3])
        scan_params = _page_params(page)
        scan_rotation = _authoritative_rotation(snapshot, scan_params)
        scan_boxes = _parse_crop_regions(scan_params)
        if (abs(scan_rotation) >= 1e-6 or scan_boxes) and raw_array.ndim == 4:
            raw_array = np.asarray(raw_array, dtype=np.float64)
            spatial_shape = tuple(int(size) for size in raw_array.shape[:3])
            if abs(scan_rotation) >= 1e-6 and roles[:2] == ["X", "Y"]:
                border = np.asarray(xy_canvas_mask(spatial_shape[:2], scan_rotation), dtype=bool)
                frames = []
                for frame_index in range(raw_array.shape[3]):
                    frame = raw_array[..., frame_index]
                    finite = np.isfinite(frame)
                    filled = np.where(finite, frame, 0.0).astype(np.float32)
                    rotated = _ndimage_rotate(filled, scan_rotation, axes=(0, 1), reshape=False,
                                              order=1, mode="constant", cval=0.0).astype(np.float64)
                    mask = np.broadcast_to(border[..., None], frame.shape).copy()
                    if not bool(finite.all()):
                        rotated_finite = _ndimage_rotate(
                            finite.astype(np.float32), scan_rotation, axes=(0, 1),
                            reshape=False, order=0, mode="constant", cval=0.0,
                        )
                        mask &= rotated_finite > 0.5
                    frames.append(np.where(mask, rotated, np.nan))
                raw_array = np.stack(frames, axis=3)
            if scan_boxes:
                coords3 = {}
                for role in roles:
                    values = np.asarray(vals[role], dtype=np.float64)
                    if values.size != spatial_shape[len(coords3)]:
                        values = np.arange(spatial_shape[len(coords3)], dtype=np.float64)
                    coords3[role] = values
                context = {
                    "view": "3d", "data": raw_array[..., 0], "coords": coords3,
                    "full_shape": spatial_shape, "rotation_angle": scan_rotation,
                }
                try:
                    result_ctx = apply_crop_regions(context, scan_boxes, rotation_angle=scan_rotation)
                    if result_ctx.get("crop_empty") or result_ctx.get("view") != "3d":
                        raise Rejected("empty_source", message="页面裁剪后没有可做逐帧积分的三维数据。")
                    bounds = result_ctx.get("data_bounds")
                    if isinstance(bounds, (list, tuple)) and len(bounds) == 6:
                        slices = tuple(slice(int(bounds[2 * i]), int(bounds[2 * i + 1]) + 1)
                                       for i in range(3)) + (slice(None),)
                        raw_array = np.ascontiguousarray(raw_array[slices])
                        vals = {
                            role: np.asarray(coords3[role][bounds[2 * i]:bounds[2 * i + 1] + 1],
                                             dtype=np.float64)
                            for i, role in enumerate(roles)
                        }
                except Rejected:
                    raise
                except Exception as exc:
                    raise Rejected("input_unavailable", reason="crop_replay_failed",
                                   message="页面选区裁剪无法重放：" + str(exc)[:160])
        # 构造仅空间的三维选取掩膜（不依赖数据值）。
        dummy = np.zeros(tuple(int(vals[role].size) for role in roles), dtype=np.float64)
        spatial_mask = _selection_mask(dummy, roles, vals, args)
        if not np.any(spatial_mask):
            raise Rejected("input_unavailable", reason="empty_range")
        masked = np.where(spatial_mask[..., None], raw_array, np.nan)
        valid = np.isfinite(masked)
        sums = np.nansum(masked, axis=(0, 1, 2), dtype=np.float64)
        any_valid = np.any(valid, axis=(0, 1, 2))
        y_values = np.where(any_valid, sums, np.nan)
        xlabel = str(getattr(scan, "label", "") or "Scan")
        unit = str(getattr(scan, "unit", "") or "")
        result_id = "res-" + uuid.uuid4().hex[:12]
        curve = {
            "x": scan_values.tolist(),
            "y": y_values.tolist(),
            "xlabel": xlabel,
            "x_unit": unit,
            "x_axis_key": "delay",
        }
        measured = {
            "operation": "scan",
            "boxes": [list(box) for box in (args.get("boxes") or ())],
            "ranges": {str(k): list(v) for k, v in (args.get("ranges") or {}).items()},
            "frame_count": int(scan_values.size),
            "point_count": int(y_values.size),
            "valid_frames": int(np.count_nonzero(np.isfinite(y_values))),
            "total": float(np.nansum(y_values)) if np.isfinite(y_values).any() else None,
            "trace": {"x_min": float(scan_values.min()), "x_max": float(scan_values.max())},
            "checks": [{"total": float(value) if np.isfinite(value) else None} for value in y_values.tolist()],
        }
        runtime._measure_results[result_id] = {
            "result_id": result_id, "operation": "scan", "source_id": source_id,
            "page_id": page_id, "revision": revision, "title": str(getattr(page, "title", "") or ""),
            "curve": curve, "map": None, "measured": measured,
            "axis_info": {"E": {"label": str(getattr(axes[2], "label", "") or "E") if len(axes) > 2 else "E"}},
        }
        return {"ok": True, "result_id": result_id, "source_id": source_id, "page_id": page_id,
                "revision": revision, "operation": "scan", "measured": measured,
                "frame_count": int(scan_values.size)}

    snapshot = captured if captured is not None else _snapshot(runtime, page_id)
    snapshot, _ordered, _meta, _rotation = _replay_page_view(snapshot, page)
    data, ordered, meta = _canonical(snapshot)
    roles = [role for role, _values in ordered]
    values = {role: vals for role, vals in ordered}
    axis = str(args.get("axis") or "E")
    if operation == "peaks":
        if args.get("layers") and operation != "peaks":
            raise invalid("operation", "layers 和 extrema 只用于 peaks")
        if axis not in roles:
            raise invalid("axis", "当前页面缺少该轴")
    if axis not in roles and operation in ("profile", "map", "peaks"):
        raise invalid("axis", f"当前快照不含轴 {axis}；可用：{', '.join(roles)}")
    if operation in ("stats", "scan") and args.get("axis") is not None:
        raise invalid("axis", "stats 和 scan 请省略 axis")
    if operation == "stats" and args.get("border") is not None:
        pass
    if operation in ("stats", "profile", "peaks", "map") and args.get("border") is not None and operation != "stats":
        raise invalid("border", "背景对照只用于 stats")

    mask = _selection_mask(data, roles, values, args)
    if operation == "peaks" and args.get("layers"):
        if axis not in roles:
            raise invalid("axis", "peaks 需要投影法向轴")
        axis_index = roles.index(axis)
        layers = [int(item) for item in args.get("layers") or ()]
        layer_mask = np.zeros(data.shape[axis_index], dtype=bool)
        for item in layers:
            if not 0 <= item < layer_mask.size:
                raise invalid("layers", f"层号需在 0–{layer_mask.size - 1}")
            layer_mask[item] = True
        shape = [1] * data.ndim
        shape[axis_index] = layer_mask.size
        mask &= layer_mask.reshape(shape)
    if not np.any(mask):
        raise Rejected("input_unavailable", reason="empty_range")
    masked = np.where(mask, data, np.nan)
    measured: Dict[str, Any] = {"operation": operation, "units": str(args.get("units") or "index")}
    if args.get("ranges"):
        measured["ranges"] = {str(k): list(v) for k, v in args["ranges"].items()}
    if args.get("boxes"):
        measured["boxes"] = [list(box) for box in args["boxes"]]
    curve = None
    map_payload = None

    if operation == "stats":
        summary = _summary(masked)
        if summary["count"] == 0:
            raise Rejected("input_unavailable", reason="empty_range")
        measured.update(summary)
        if args.get("border") is not None:
            border = max(1, int(args.get("border") or 1))
            roi = args.get("roi_axes") or [key for key in ("X", "Y") if key in roles] or roles[:2]
            if len(roi) == 2 and all(role in roles for role in roi):
                da, db = roles.index(roi[0]), roles.index(roi[1])
                region = np.zeros(data.shape, dtype=bool)
                # 盒子情况：围绕 boxes 外扩 border
                if args.get("boxes"):
                    units = str(args.get("units") or "index")
                    for box in args["boxes"]:
                        ka = _range_keep(values[roi[0]], [box[0], box[1]], units)
                        kb = _range_keep(values[roi[1]], [box[2], box[3]], units)
                        idx_a = np.nonzero(ka)[0]
                        idx_b = np.nonzero(kb)[0]
                        if idx_a.size and idx_b.size:
                            a0, a1 = max(0, idx_a.min() - border), min(data.shape[da] - 1, idx_a.max() + border)
                            b0, b1 = max(0, idx_b.min() - border), min(data.shape[db] - 1, idx_b.max() + border)
                            sl = [slice(None)] * data.ndim
                            sl[da] = slice(a0, a1 + 1)
                            sl[db] = slice(b0, b1 + 1)
                            region[tuple(sl)] = True
                else:
                    idx_per_dim: Dict[int, Tuple[int, int]] = {}
                    for role in roi:
                        dim = roles.index(role)
                        keep = np.nonzero(np.any(mask, axis=tuple(i for i in range(data.ndim) if i != dim)))[0]
                        if keep.size:
                            idx_per_dim[dim] = (max(0, int(keep.min()) - border), min(data.shape[dim] - 1, int(keep.max()) + border))
                    if len(idx_per_dim) == 2:
                        region = np.ones(data.shape, dtype=bool)
                        for dim, (low, high) in idx_per_dim.items():
                            shape = [1] * data.ndim
                            shape[dim] = data.shape[dim]
                            keep_dim = np.zeros(data.shape[dim], dtype=bool)
                            keep_dim[low:high + 1] = True
                            region &= keep_dim.reshape(shape)
                background = region & ~mask
                bg_values = np.where(background, data, np.nan)
                measured["border"] = _summary(bg_values)
        curve = None
    elif operation == "profile":
        axis_index = roles.index(axis)
        other = tuple(i for i in range(data.ndim) if i != axis_index)
        if other:
            valid_any = np.any(np.isfinite(masked), axis=other)
            summed = np.nansum(masked, axis=other, dtype=np.float64)
            trace = np.where(valid_any, summed, np.nan)
        else:
            trace = masked
        finite = np.isfinite(trace)
        if not np.any(finite):
            raise Rejected("input_unavailable", reason="empty_range")
        axis_values = values[axis]
        peak_index = int(np.nanargmax(trace))
        peak_value = float(trace[peak_index])
        half = peak_value / 2.0 if peak_value != 0 else 0.0
        above = np.nonzero(finite & (trace >= half))[0]
        low_index, high_index = (int(above.min()), int(above.max())) if above.size else (peak_index, peak_index)
        measured.update({
            "axis": axis,
            "point_count": int(trace.size),
            "total": float(np.nansum(trace)),
            "peak": {"index": peak_index, "coordinate": float(axis_values[peak_index]), "value": peak_value},
            "half_max": {
                "level": float(half),
                "indices": [low_index, high_index],
                "coordinates": [float(axis_values[low_index]), float(axis_values[high_index])],
            },
            "trace": {"size": int(trace.size), "minimum": float(np.nanmin(trace)), "maximum": peak_value},
        })
        curve = {"x": axis_values.tolist(), "y": [float(v) if np.isfinite(v) else None for v in trace],
                 "xlabel": meta.get(axis, {}).get("label", axis), "x_axis_key": axis}
        map_payload = None
    elif operation == "peaks":
        measured.update({"axis": axis, "extrema": args.get("extrema") or "max"})
        if args.get("grouped"):
            groups = _grouped_peaks(data, roles, values, axis, args, mask)
            measured.update(groups=groups, count=sum(len(row["peaks"]) for row in groups))
        else:
            peaks_out = _projection_peaks(masked, roles, values, axis, args)
            measured.update(peaks=peaks_out, count=len(peaks_out))
        map_payload = None
    elif operation == "map":
        axis_index = roles.index(axis)
        other_indices = tuple(i for i in range(data.ndim) if i != axis_index)
        if len(other_indices) < 2:
            raise Rejected("unsupported_page_kind", message="一维数据不能生成投影二维图。")
        valid_any = np.any(np.isfinite(masked), axis=axis_index)
        summed = np.nansum(masked, axis=axis_index, dtype=np.float64)
        projection = np.where(valid_any, summed, np.nan)
        remaining_roles = [roles[i] for i in other_indices][:2]
        if projection.shape != (values[remaining_roles[0]].size, values[remaining_roles[1]].size):
            raise Rejected("unsupported_page_kind", message="投影维度与剩余轴不匹配。")
        x_role, y_role = remaining_roles
        map_payload = {
            "axes": [x_role, y_role],
            "x": values[x_role].tolist(),
            "y": values[y_role].tolist(),
            "data": [[float(v) if np.isfinite(v) else None for v in row] for row in projection],
            "xlabel": meta.get(x_role, {}).get("label", x_role),
            "ylabel": meta.get(y_role, {}).get("label", y_role),
            "x_unit": meta.get(x_role, {}).get("unit", ""),
            "y_unit": meta.get(y_role, {}).get("unit", ""),
            "value_label": "Intensity",
            "value_unit": "",
        }
        finite = _finite(projection)
        measured.update({
            "axis": axis, "axes": [x_role, y_role],
            "shape": [int(projection.shape[0]), int(projection.shape[1])],
            "count": int(finite.size),
            "total": float(finite.sum(dtype=np.float64)) if finite.size else None,
            "minimum": float(finite.min()) if finite.size else None,
            "maximum": float(finite.max()) if finite.size else None,
        })

    result_id = "res-" + uuid.uuid4().hex[:12]
    runtime._measure_results[result_id] = {
        "result_id": result_id,
        "operation": operation,
        "source_id": source_id,
        "page_id": page_id,
        "revision": revision,
        "title": str(getattr(page, "title", "") or ""),
        "curve": curve,
        "map": map_payload,
        "measured": measured,
        "axis_info": meta,
        "units": str(args.get("units") or "index"),
    }
    receipt = {
        "ok": True,
        "result_id": result_id,
        "source_id": source_id,
        "page_id": page_id,
        "revision": revision,
        "operation": operation,
        "measured": measured,
    }
    for key in ("total", "mean", "count", "minimum", "maximum", "peak", "half_max", "axis", "peaks", "shape", "border"):
        if key in measured:
            receipt[key] = measured[key]
    return receipt


# --------------------------------------------------------------------------- preview / commit_result


def _render_result_png(result: Mapping[str, Any]) -> Tuple[bytes, Dict[str, Any]]:
    curve = result.get("curve")
    map_spec = result.get("map")
    figure = Figure(figsize=(7.2, 4.6), layout="constrained")
    if isinstance(curve, Mapping) and curve.get("x") is not None:
        ax = figure.subplots()
        x = np.asarray(curve["x"], dtype=np.float64)
        y = np.asarray([np.nan if item is None else item for item in curve["y"]], dtype=np.float64)
        ax.plot(x, y)
        ax.set_xlabel(str(curve.get("xlabel") or "Coordinate"), parse_math=False)
        ax.set_ylabel("Intensity")
        metadata = {"curve_count": 1}
    elif isinstance(map_spec, Mapping) and map_spec.get("data") is not None:
        ax = figure.subplots()
        x = np.asarray(map_spec["x"], dtype=np.float64)
        y = np.asarray(map_spec["y"], dtype=np.float64)
        data = np.asarray(map_spec["data"], dtype=np.float64)
        if data.shape == (x.size, y.size):
            ax.pcolormesh(x, y, data.T, shading="nearest", cmap="magma")
        else:
            ax.imshow(data, origin="lower", aspect="auto", cmap="magma")
        ax.set_xlabel(str(map_spec.get("xlabel") or "X"), parse_math=False)
        ax.set_ylabel(str(map_spec.get("ylabel") or "Y"), parse_math=False)
        metadata = {"shape": [int(data.shape[0]), int(data.shape[1])]}
    else:
        raise Rejected("empty_plot", message="该临时结果没有可绘制图像。")
    from io import BytesIO

    stream = BytesIO()
    FigureCanvasAgg(figure).print_png(stream)
    return stream.getvalue(), metadata


def preview(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    result_id = str(args.get("result_id") or "")
    result = (getattr(runtime, "_measure_results", {}) or {}).get(result_id)
    if result is None:
        raise Rejected("not_found", message=f"找不到临时结果 {result_id}，请重新调用 measure。")
    _page, source_id, page_id, revision = _target(runtime, session, args)
    if str(result.get("page_id") or "") != page_id:
        raise Rejected("stale_target", reason="target_changed", field="page_id", executed=False,
                       next_action="临时结果属于其他页面：请对原页重新调用 measure 后再预览。")
    _check_revision(args.get("revision"), revision)
    if result.get("revision") != revision:
        raise Rejected("stale_target", reason="revision_changed", field="revision", executed=False,
                       next_action="页面已变化：请对同一页面调用 describe_page 获取新 revision 并重新 measure。")
    payload: Dict[str, Any] = {
        "ok": True,
        "result_id": result_id,
        "source_id": source_id,
        "page_id": page_id,
        "revision": revision,
        "operation": result.get("operation"),
        "measured": result.get("measured"),
    }
    if args.get("image"):
        png, metadata = _render_result_png(result)
        image_id = "img-" + uuid.uuid4().hex[:16]
        runtime._images[image_id] = png
        runtime._plot_refs[image_id] = {
            "image_id": image_id, "page_id": page_id, "source_id": source_id,
            "revision": revision, "panels": (), "result_id": result_id, "created": time.time(),
        }
        payload.update({"image_id": image_id, "bytes": len(png), **metadata})
    return payload


def _curve_snapshot_dict(curve: Mapping[str, Any], *, title: str, curve_kind: str = "",
                         curve_id: str = "main", label: str = "") -> Dict[str, Any]:
    return {
        "curve_kind": curve_kind or None,
        "curve_id": curve_id,
        "title": title or "Curve",
        "source_title": title or "",
        "label": label or title or "Curve",
        "xlabel": str(curve.get("xlabel") or ""),
        "x_axis_key": str(curve.get("x_axis_key") or "E"),
        "x_data": [float(v) if np.isfinite(v) else None
                   for v in np.asarray(curve.get("x"), dtype=np.float64).tolist()],
        "y_data": [float(v) if v is not None and np.isfinite(v) else None
                   for v in np.asarray(curve.get("y"), dtype=np.float64).tolist()],
    }


def commit_result(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    result_id = str(args.get("result_id") or "")
    artifact = str(args.get("artifact") or "").strip()
    criterion = str(args.get("criterion") or "").strip()
    request_id = str(args.get("request_id") or "")
    if artifact not in ("slice_xy", "slice_xz", "slice_yz", "slice_dos"):
        raise invalid("artifact", "slice_xy / slice_xz / slice_yz / slice_dos")
    if not criterion:
        raise invalid("criterion", "非空判据")
    if not request_id:
        raise invalid("request_id", "唯一请求 ID")
    result = (getattr(runtime, "_measure_results", {}) or {}).get(result_id)
    if result is None:
        raise Rejected("not_found", message="找不到临时测量结果，请重新 measure。")
    if result.get("page_id") != page_id:
        raise Rejected("stale_target", reason="target_changed", field="page_id", executed=False,
                       next_action="临时结果属于其他页面：请对原页重新 measure。")
    if result.get("revision") != revision:
        raise Rejected("stale_target", reason="revision_changed", field="revision", executed=False,
                       next_action="页面已变化：请重新 measure 后再提交。")

    def _commit() -> Dict[str, Any]:
        committed = getattr(runtime, "_committed_results", None)
        if committed is None:
            committed = {}
            runtime._committed_results = committed
        key = (result_id, artifact)
        if key in committed:
            return failure(
                "repeated_operation",
                message="这个临时结果与产物已经提交过；请核对原回执并继续后续步骤。",
                executed=False,
            )
        title = str(getattr(page, "title", "") or "Result")
        if artifact == "slice_dos":
            curve = result.get("curve")
            if not isinstance(curve, Mapping) or curve.get("x") is None:
                raise Rejected("invalid_value", field="artifact", reason="not_a_curve",
                               next_action="slice_dos 需要 scan 或 profile 产生的曲线结果。")
            base = _curve_snapshot_dict(curve, title="Slice Integrated Intensity", curve_kind="slice_dos",
                                        curve_id="main", label="Slice-DOS")
            params = {
                "base_curve": base,
                "measured_scan": {
                    "x": base["x_data"],
                    "y": [value if value == value else None for value in base["y_data"]],
                    "xlabel": base["xlabel"],
                },
                "source_page_id": page_id,
                "source_title": title,
                "xlabel": base["xlabel"],
                "x_axis_key": str(curve.get("x_axis_key") or "delay"),
                "criterion": criterion,
            }
            page_kind = "builtin:slice_dos"
            page_title = f"切片积分 · {title}"[:60]
        else:
            map_spec = result.get("map")
            expected_axes = {"slice_xy": {"X", "Y"}, "slice_xz": {"X", "E"}, "slice_yz": {"Y", "E"}}[artifact]
            if not isinstance(map_spec, Mapping) or map_spec.get("data") is None:
                raise Rejected("invalid_value", field="artifact", reason="not_a_map",
                               next_action="切面结果需要 measure(operation='map') 产生的二维结果。")
            axes = set(map_spec.get("axes") or ())
            if axes != expected_axes:
                raise Rejected("invalid_value", field="artifact", reason="axis_mismatch",
                               expected=sorted(expected_axes), actual=sorted(axes),
                               next_action="按结果的剩余两轴选择对应 artifact。")
            data = map_spec["data"]
            spec = {
                "x": map_spec["x"],
                "y": map_spec["y"],
                "data": data if data and isinstance(data[0], list) else data,
                "xlabel": map_spec.get("xlabel") or "",
                "ylabel": map_spec.get("ylabel") or "",
                "value_label": map_spec.get("value_label") or "Intensity",
                "value_unit": map_spec.get("value_unit") or "",
                "x_unit": map_spec.get("x_unit") or "",
                "y_unit": map_spec.get("y_unit") or "",
            }
            params = {
                "map": spec,
                "source_page_id": page_id,
                "source_title": title,
                "criterion": criterion,
            }
            page_kind = "builtin:generic_map2d"
            page_title = f"二维结果 · {title}"[:60]
        receipt = runtime.workspace.create_page(
            page_kind,
            source_id=source_id or None,
            params=params,
            title=page_title,
            open_view=False,
            activate=False,
        )
        payload = _receipt_dict(receipt)
        if not payload.get("ok"):
            return failure(str(payload.get("code") or "action_failed"), message=str(payload.get("message") or "创建结果页失败。"))
        new_page_id = str(payload.get("page_id") or "")
        committed[key] = new_page_id
        return {
            "ok": True,
            "code": "ok",
            "message": f"已登记 {artifact} 结果页。",
            "result_id": result_id,
            "artifact": artifact,
            "kind": artifact,
            "criterion": criterion,
            "source_id": source_id,
            "page_id": new_page_id,
            "result_page_id": new_page_id,
            "source_page_id": page_id,
            "revision": revision,
        }

    return _idempotent(runtime, request_id, args, _commit)


# --------------------------------------------------------------------------- inspect_controls / operate_control


def _control_type(value: Any) -> str:
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, str):
        return "string"
    return "json"


def _is_placeholder_page(runtime: Any, page: Any) -> bool:
    page_kind_value = str(getattr(page, "page_kind", "") or "")
    if not page_kind_value or runtime.ctx is None:
        return False
    try:
        from bandscope.contracts.services import EXT_PAGE_TYPES

        providers = list(runtime.ctx.contributions(EXT_PAGE_TYPES) or ())
    except Exception:
        return False
    for provider in providers:
        if str(getattr(provider, "page_kind", "") or "") == page_kind_value:
            return bool(getattr(provider, "is_missing_plugin_placeholder", False))
    return False


def _map_ui_control(key: str, value: Any, section: str = "main") -> Dict[str, Any]:
    serialized = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    return {
        "id": f"param:{key}",
        "label": key,
        "section": section,
        "type": _control_type(value),
        "value": serialized,
        "value_type": _control_type(value),
        "editable": True,
        "description": "通过 workspace.update_page_params 写回页面参数。",
    }


def inspect_controls(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    view_id = _find_view_id(runtime, page_id)
    if not view_id:
        raise Rejected(
            "stale_target", reason="focus_changed", field="page_id", executed=False,
            next_action="目标页未绑定任何视图：请先调用 manage_view(action='activate_page') 激活该页面后再检查控件。",
        )
    section = str(args.get("section") or "main")
    if section not in ("main", "widgets", "canvas", "denoise"):
        raise invalid("section", "main / widgets / canvas / denoise")
    search = str(args.get("search") or "").strip().lower()
    params = _page_params(page)
    placeholder = _is_placeholder_page(runtime, page)
    controls: List[Dict[str, Any]] = []
    if section in ("main", "denoise"):
        for key in sorted(params):
            if section == "denoise" and "denoise" not in str(key).lower():
                continue
            control = _map_ui_control(str(key), params[key], section=section)
            if placeholder:
                control["editable"] = False
                control["description"] = "缺失插件占位页只读参数，不能修改。"
            controls.append(control)
        if section == "main":
            for action_id, label in (
                ("action:refresh", "刷新当前视图"),
                ("action:activate", "激活当前页面"),
                ("action:duplicate", "复制当前页面并打开"),
            ):
                controls.append({
                    "id": action_id, "label": label, "section": "main",
                    "type": "action", "value": "click", "editable": True,
                    "description": "页面操作，经工作区/画布契约执行。",
                })
    elif section == "widgets":
        contributions = getattr(runtime, "_live_contributions", lambda: [])()
        for item in contributions:
            controls.append({
                "id": f"tool:{item.tool_id}",
                "label": str(item.title or item.tool_id),
                "section": "widgets",
                "type": "action",
                "value": "click",
                "op_class": getattr(getattr(item, "op_class", None), "value", str(getattr(item, "op_class", ""))),
                "description": str(item.description_plain or ""),
            })
    elif section == "canvas":
        contributions = []
        try:
            from bandscope.contracts.services import EXT_CANVAS_TOOLS

            contributions = list(runtime.ctx.contributions(EXT_CANVAS_TOOLS) or ())
        except Exception:
            contributions = []
        active_tool = None
        if runtime.canvas is not None and view_id:
            try:
                active_tool = runtime.canvas.active_tool(view_id)
            except Exception:
                active_tool = None
        active_tool_id = str(getattr(active_tool, "tool_id", "") or "")
        for provider in contributions:
            tool_id = str(getattr(provider, "tool_id", "") or "")
            if not tool_id:
                continue
            controls.append({
                "id": f"canvas_tool:{tool_id}",
                "label": str(getattr(provider, "title", "") or tool_id),
                "section": "canvas",
                "type": "action",
                "value": "click",
                "active": tool_id == active_tool_id,
                "description": "激活画布 2D/3D 原图工具（canvas.activate_tool）。",
            })
    if search:
        controls = [
            item for item in controls
            if search in str(item.get("id", "")).lower()
            or search in str(item.get("label", "")).lower()
            or search in str(item.get("description", "")).lower()
        ]
    return {
        "ok": True,
        "source_id": source_id,
        "page_id": page_id,
        "revision": revision,
        "view_id": view_id,
        "section": section,
        "readonly_placeholder": placeholder,
        "controls": controls,
        "count": len(controls),
    }


def _parse_control_value(text: Any) -> Any:
    raw = str(text if text is not None else "").strip()
    if raw == "click":
        return "click"
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


def operate_control(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    control_id = str(args.get("control_id") or "").strip()
    value = _parse_control_value(args.get("value"))
    request_id = str(args.get("request_id") or "")
    if not control_id:
        raise invalid("control_id", "先调用 inspect_controls 获取控件 id")
    if request_id and not runtime.workspace:
        raise Rejected("input_unavailable")

    def _run() -> Dict[str, Any]:
        workspace = runtime.workspace
        params = _page_params(page)
        if control_id.startswith("param:") and _is_placeholder_page(runtime, page):
            raise Rejected("not_authorized", field="control_id",
                           message="缺失插件占位页为只读占位，不能修改页面参数。")
        if control_id.startswith("param:"):
            key = control_id[len("param:"):]
            if key not in params:
                raise Rejected("invalid_arguments", field="control_id",
                               next_action="控件 id 不存在于当前页面参数；请重新 inspect_controls。")
            receipt = workspace.update_page_params(page_id, {key: value}, recompute=True)
            payload = _receipt_dict(receipt)
            if not payload.get("ok"):
                return failure(str(payload.get("code") or "action_failed"),
                               message=str(payload.get("message") or "更新页面参数失败。"))
            refreshed = workspace.get_page(page_id)
            stored = _page_params(refreshed).get(key) if refreshed is not None else None
            return {
                "ok": True, "code": "ok", "message": f"已更新页面参数 {key}。",
                "source_id": source_id, "page_id": page_id,
                "control_id": control_id, "applied": value, "stored": stored,
                "revision": _target(runtime, session, {"page_id": page_id})[3],
            }
        if control_id == "action:refresh":
            view_id = _find_view_id(runtime, page_id)
            if not view_id or runtime.canvas is None:
                return failure("view_not_found", message="页面没有绑定视图。")
            try:
                runtime.canvas.refresh_view(view_id)
            except Exception as exc:  # noqa: BLE001
                return failure("action_failed", message=str(exc)[:300])
            return {"ok": True, "code": "ok", "message": "已请求刷新视图。", "view_id": view_id,
                    "source_id": source_id, "page_id": page_id, "control_id": control_id}
        if control_id == "action:activate":
            payload = _receipt_dict(workspace.activate_page(page_id))
            payload.update({"source_id": source_id, "page_id": page_id, "control_id": control_id})
            return payload
        if control_id == "action:duplicate":
            payload = _receipt_dict(workspace.duplicate_page(page_id, open_view=True, activate=True))
            payload.update({"source_id": source_id, "page_id": page_id, "control_id": control_id})
            return payload
        if control_id.startswith("canvas_tool:"):
            tool_id = control_id[len("canvas_tool:"):]
            view_id = _find_view_id(runtime, page_id)
            if not view_id or runtime.canvas is None:
                return failure("view_not_found", message="页面没有绑定视图。")
            try:
                ok = bool(runtime.canvas.activate_tool(view_id, tool_id))
            except Exception as exc:  # noqa: BLE001
                return failure("action_failed", message=str(exc)[:300])
            return {"ok": ok, "code": "ok" if ok else "tool_unavailable",
                    "message": "已激活画布工具。" if ok else "画布工具不可用或已被互斥抢占。",
                    "source_id": source_id, "page_id": page_id, "view_id": view_id,
                    "control_id": control_id, "tool_id": tool_id}
        if control_id.startswith("tool:"):
            name = control_id[len("tool:"):]
            params_in = value if isinstance(value, dict) else {}
            result = runtime.execute_tool(name, params_in, session_id=getattr(session, "id", None))
            result = dict(result)
            result.setdefault("source_id", source_id)
            result.setdefault("page_id", page_id)
            result["control_id"] = control_id
            return result
        raise Rejected("invalid_arguments", field="control_id",
                       next_action="未知控件 id；请重新 inspect_controls。")

    return _idempotent(runtime, request_id, args, _run)


# --------------------------------------------------------------------------- run_selection_edc


def _selection_entries(runtime: Any, page_id: str, params: Mapping[str, Any]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    shell = runtime.shell
    if shell is not None:
        try:
            view_id = _find_view_id(runtime, page_id)
            receipt = shell.execute_command(
                "builtin.crop_selection:list_selections",
                **({"view_id": view_id} if view_id else {}),
            )
            if getattr(receipt, "ok", False):
                body = _receipt_dict(getattr(receipt, "result", None))
                raw = body.get("entries")
                if isinstance(raw, list) and raw:
                    for item in raw:
                        if not isinstance(item, Mapping):
                            continue
                        selection = item.get("selection")
                        if isinstance(selection, Mapping):
                            entries.append({
                                "selection_id": str(item.get("selection_id")),
                                "label": str(item.get("label") or item.get("name") or item.get("selection_id")),
                                "selection": dict(selection),
                            })
                    return entries
        except Exception:
            pass
    raw = params.get("selections")
    if isinstance(raw, list):
        for index, item in enumerate(raw, 1):
            if not isinstance(item, Mapping):
                continue
            selection = item.get("selection")
            if selection is None and "view" in item and "bounds" in item:
                selection = dict(item)
            if isinstance(selection, Mapping):
                sid = item.get("selection_id", index)
                entries.append({
                    "selection_id": str(sid),
                    "label": str(item.get("label") or item.get("name") or sid),
                    "selection": dict(selection),
                })
    return entries


def _box_mask(box: CropSelection, roles: List[str], values: Dict[str, np.ndarray],
              shape: Tuple[int, ...]) -> np.ndarray:
    mask = np.ones(shape, dtype=bool)
    for index, role in enumerate(box.axes):
        low, high = sorted((float(box.bounds[index * 2]), float(box.bounds[index * 2 + 1])))
        if role not in roles:
            continue
        if box.logical_bounds is not None and len(box.logical_bounds) == len(box.axes) * 2:
            start, stop = sorted((int(box.logical_bounds[index * 2]), int(box.logical_bounds[index * 2 + 1])))
            dim = roles.index(role)
            keep = np.zeros(values[role].size, dtype=bool)
            keep[max(0, start):min(values[role].size, stop + 1)] = True
        else:
            dim = roles.index(role)
            keep = (values[role] >= low) & (values[role] <= high)
        reshape = [1] * len(shape)
        reshape[dim] = keep.size
        mask &= keep.reshape(reshape)
    return mask


def _selection_mask_for_box(box: CropSelection, ordered: List[Tuple[str, np.ndarray]],
                            shape: Tuple[int, ...], rotation: float,
                            normal_index_bounds: Optional[Tuple[int, int]] = None) -> np.ndarray:
    """按选区自身视图构建数据网格上的掩膜（支持 3D 与 2D 选区、逻辑边界与旋转几何）。"""
    roles = [role for role, _values in ordered]
    values = {role: vals for role, vals in ordered}
    if box.view == "3d":
        if len(roles) != 3 or set(roles) != set(SPATIAL_KEYS):
            raise Rejected("invalid_selection", message="三维 EDC 选区需要完整的 X/Y/E 三维来源。")
        coords = {role: np.asarray(values[role], dtype=np.float64) for role in SPATIAL_KEYS}
        spatial_shape = tuple(int(coords[role].size) for role in SPATIAL_KEYS)
        full = selection_grid_mask(box, coords, spatial_shape, rotation_angle=rotation)
        if roles != list(SPATIAL_KEYS):
            order = [SPATIAL_KEYS.index(role) for role in roles]
            full = np.transpose(full, order)
        return np.asarray(full, dtype=bool)
    if box.view == "2d":
        if len(roles) == 2:
            if len(set(box.axes)) != 2 or set(box.axes) != set(roles):
                raise Rejected("invalid_selection", message="二维 EDC 选区必须与该页双轴匹配。")
            missing = next(role for role in SPATIAL_KEYS if role not in roles)
            full_shape = tuple(int(values[role].size) if role in roles else 1 for role in SPATIAL_KEYS)
            coords = {
                role: (np.asarray(values[role], dtype=np.float64) if role in roles
                       else np.asarray([0.0], dtype=np.float64))
                for role in SPATIAL_KEYS
            }
            full = selection_grid_mask(box, coords, full_shape, rotation_angle=rotation,
                                       normal_index_bounds=(0, 0))
            axis = SPATIAL_KEYS.index(missing)
            mask = np.take(np.asarray(full, dtype=bool), 0, axis=axis)
            remaining = [role for role in SPATIAL_KEYS if role != missing]
            if remaining != roles:
                mask = np.transpose(mask, [remaining.index(role) for role in roles])
            return np.asarray(mask, dtype=bool)
        if len(roles) == 3 and normal_index_bounds is not None:
            coords = {role: np.asarray(values[role], dtype=np.float64) for role in SPATIAL_KEYS}
            spatial_shape = tuple(int(coords[role].size) for role in SPATIAL_KEYS)
            full = selection_grid_mask(box, coords, spatial_shape, rotation_angle=rotation,
                                       normal_index_bounds=normal_index_bounds)
            if roles != list(SPATIAL_KEYS):
                order = [SPATIAL_KEYS.index(role) for role in roles]
                full = np.transpose(full, order)
            return np.asarray(full, dtype=bool)
        if len(roles) == 3:
            raise Rejected("invalid_selection", message="三维 EDC 来源只接受三维选区。")
    raise Rejected("invalid_selection", message="选区视图与当前页面不匹配。")


def _format_axis_label(axis_meta: Optional[Mapping[str, Any]], default_role: str = "E") -> str:
    if not isinstance(axis_meta, Mapping):
        return f"{default_role} (index)"
    label = str(axis_meta.get("label") or default_role).strip()
    unit = str(axis_meta.get("unit") or "").strip()
    if unit:
        return label if f"({unit})" in label else f"{label} ({unit})"
    if "index" in label.lower() or "索引" in label:
        return label
    return f"{label} (index)"


def _edc_curve_for_box(data: np.ndarray, ordered: List[Tuple[str, np.ndarray]],
                       mask: np.ndarray, *, page_title: str, label: str, curve_id: str,
                       e_meta: Optional[Mapping[str, Any]] = None) -> Optional[Dict[str, Any]]:
    roles = [role for role, _ in ordered]
    if "E" not in roles:
        return None
    values = {role: vals for role, vals in ordered}
    e_index = roles.index("E")
    other = tuple(i for i in range(data.ndim) if i != e_index)
    masked = np.where(mask, data, np.nan)
    finite_masked = np.isfinite(masked)
    if not np.any(finite_masked):
        return None
    valid_any = np.any(finite_masked, axis=other)
    mask_e = np.any(mask, axis=other)
    summed = np.nansum(masked, axis=other, dtype=np.float64)
    y_full = np.where(valid_any, summed, np.nan)
    x_full = np.asarray(values["E"], dtype=np.float64)
    x_sel = x_full[mask_e]
    y_sel = y_full[mask_e]
    valid_x = x_full[valid_any & np.isfinite(x_full)]
    valid_y = y_full[valid_any]
    xlabel = _format_axis_label(e_meta, "E")
    return {
        "curve_kind": "edc_curve",
        "curve_id": curve_id,
        "title": page_title or "EDC",
        "source_title": page_title or "",
        "label": label,
        "xlabel": xlabel,
        "x_axis_key": "E",
        "x_data": [float(v) if np.isfinite(v) else None for v in x_sel.tolist()],
        "y_data": [float(v) if np.isfinite(v) else None for v in y_sel.tolist()],
        "point_count": int(np.count_nonzero(valid_any)),
        "voxel_count": int(np.count_nonzero(finite_masked)),
        "masked_voxel_count": int(np.count_nonzero(mask)),
        "x_range": [float(np.nanmin(valid_x)), float(np.nanmax(valid_x))] if valid_x.size else None,
        "y_range": [float(np.nanmin(valid_y)), float(np.nanmax(valid_y))] if valid_y.size else None,
    }


def run_selection_edc(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    params = _page_params(page)
    entries = _selection_entries(runtime, page_id, params)
    by_id = {entry["selection_id"]: entry for entry in entries}
    requested = args.get("selection_ids")
    if requested:
        ids = [str(item) for item in requested]
        if not set(ids).issubset(by_id):
            raise Rejected("invalid_selection", message="选区编号不存在或已变更；请重新 describe_page 核对。")
    else:
        ids = [entry["selection_id"] for entry in entries]
    if not ids:
        raise Rejected("no_selections", message="当前页面没有可用的选区框。")
    params = _page_params(page)
    source_frozen = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else None
    axis_page = False
    axis_index: Optional[int] = None
    normal_bounds: Optional[Tuple[int, int]] = None
    if source_frozen is not None and params.get("axis_index") is not None:
        try:
            candidate = int(params.get("axis_index"))
        except (TypeError, ValueError):
            candidate = -1
        if candidate in (0, 1, 2):
            axis_page = True
            axis_index = candidate
    data: np.ndarray
    ordered: List[Tuple[str, np.ndarray]]
    meta: Dict[str, Any]
    page_rotation = 0.0
    if axis_page:
        source_page_id = str(source_frozen.get("source_page_id") or params.get("source_page_id") or "")
        source_snapshot = None
        source_view_id = None
        if getattr(runtime, "data", None) is not None and source_page_id:
            try:
                source_snapshot = runtime.data.capture_view_data(
                    page_id=source_page_id, scope="displayed_current"
                )
            except Exception:
                source_snapshot = None
        if source_snapshot is None and source_page_id:
            try:
                source_snapshot, source_view_id = runtime._snapshot_for_page(source_page_id)
            except Exception:
                source_snapshot = None
        if source_snapshot is None:
            raise Rejected("source_unavailable", message="轴积分页的三维来源数据不可用。")
        source_params = {key: source_frozen[key]
                         for key in ("crop_regions", "rotation_deg") if key in source_frozen}
        source_snapshot, _ordered_src, _meta_src, source_rotation = _replay_page_view(
            source_snapshot, source_params
        )
        data, ordered, meta = _canonical(source_snapshot)
        page_rotation = float(source_rotation or 0.0)
        roles = [role for role, _ in ordered]
        values = {role: vals for role, vals in ordered}
        if roles != list(SPATIAL_KEYS):
            raise Rejected("input_unavailable", reason="axis_mismatch",
                           message="轴积分 EDC 来源缺少完整三维轴。")
        if axis_index == 2:
            normal_bounds = (0, int(values["E"].size - 1))
        else:
            try:
                low = int(params.get("low", 0))
                up = int(params.get("up", values[SPATIAL_KEYS[axis_index]].size - 1))
            except (TypeError, ValueError):
                low, up = 0, int(values[SPATIAL_KEYS[axis_index]].size - 1)
            low = max(0, min(int(values[SPATIAL_KEYS[axis_index]].size) - 1, low))
            up = max(0, min(int(values[SPATIAL_KEYS[axis_index]].size) - 1, up))
            normal_bounds = tuple(sorted((low, up)))
        axis_regions = _parse_crop_regions(params)
        if axis_regions:
            context = {
                "view": "3d", "data": data,
                "coords": {role: np.asarray(values[role], dtype=np.float64) for role in SPATIAL_KEYS},
                "full_shape": tuple(int(size) for size in data.shape),
                "rotation_angle": page_rotation,
            }
            converted: List[CropSelection] = []
            normal_role = SPATIAL_KEYS[axis_index]
            for box in axis_regions:
                if box.view != "2d":
                    continue
                bounds: List[float] = []
                axis_coords = {role: np.asarray(values[role], dtype=np.float64) for role in SPATIAL_KEYS}
                for role in SPATIAL_KEYS:
                    if role in box.axes:
                        index = box.axes.index(role)
                        bounds.extend([float(box.bounds[2 * index]), float(box.bounds[2 * index + 1])])
                    else:
                        low_i, high_i = normal_bounds or (0, axis_coords[role].size - 1)
                        bounds.extend([float(axis_coords[role][low_i]), float(axis_coords[role][high_i])])
                try:
                    converted.append(CropSelection("3d", tuple(SPATIAL_KEYS), tuple(bounds),
                                                   box.e_flip, box.operation,
                                                   box.rotation_angle, None))
                except Exception:
                    continue
            if converted:
                try:
                    result_ctx = apply_crop_regions(context, converted, rotation_angle=page_rotation)
                    if result_ctx.get("crop_empty"):
                        raise Rejected("empty_source", message="轴积分页裁剪后没有可用的三维来源数据。")
                    if result_ctx.get("view") == "3d":
                        data = np.asarray(result_ctx.get("data"), dtype=np.float64)
                        bounds_flat = result_ctx.get("data_bounds")
                        if isinstance(bounds_flat, (list, tuple)) and len(bounds_flat) == 6:
                            fresh = []
                            for idx, role in enumerate(SPATIAL_KEYS):
                                lo_i, hi_i = int(bounds_flat[2 * idx]), int(bounds_flat[2 * idx + 1])
                                fresh.append((role, np.asarray(values[role][lo_i:hi_i + 1], dtype=np.float64)))
                            ordered = fresh
                            values = {role: vals for role, vals in ordered}
                except Rejected:
                    raise
                except Exception:
                    pass
    else:
        snapshot = _snapshot(runtime, page_id)
        snapshot, _ordered_raw, _meta_raw, page_rotation = _replay_page_view(snapshot, page)
        data, ordered, meta = _canonical(snapshot)
    roles = [role for role, _ in ordered]
    values = {role: vals for role, vals in ordered}
    if data.ndim not in (2, 3) or "E" not in roles:
        raise Rejected("unsupported_page_kind", message="选区 EDC 需要包含能量轴的二维或三维页面快照。")
    if data.ndim == 3 and roles != list(SPATIAL_KEYS):
        raise Rejected("input_unavailable", reason="axis_mismatch", message="三维数据轴不完整。")

    def _compute() -> Dict[str, Any]:
        curves: List[Dict[str, Any]] = []
        safe: List[Dict[str, Any]] = []
        for selection_id in ids:
            entry = by_id[selection_id]
            try:
                box = CropSelection.from_dict(entry["selection"])
            except Exception:
                raise Rejected("invalid_selection", message="选区几何无法解析。")
            if data.ndim == 3:
                if axis_page and axis_index is not None:
                    expected = set(SPATIAL_KEYS) - {SPATIAL_KEYS[axis_index]}
                    if box.view != "2d" or set(box.axes) != expected:
                        raise Rejected("invalid_selection",
                                       message="二维 EDC 来源只接受与其积分面双轴匹配的选区。")
                elif box.view != "3d":
                    raise Rejected("invalid_selection", message="三维 EDC 来源只接受三维选区。")
            if data.ndim == 2 and box.view != "2d":
                raise Rejected("invalid_selection", message="二维 EDC 来源只接受二维选区。")
            try:
                mask = _selection_mask_for_box(box, ordered, tuple(data.shape), page_rotation,
                                               normal_index_bounds=normal_bounds if axis_page else None)
            except Rejected:
                raise
            except Exception as exc:
                raise Rejected("invalid_selection", message="选区几何无法应用到当前页面：" + str(exc)[:120])
            curve = _edc_curve_for_box(
                data, ordered, mask, page_title=str(getattr(page, "title", "") or ""),
                label=entry.get("label") or f"Z{selection_id}",
                curve_id=f"selection:{selection_id}",
                e_meta=meta.get("E"),
            )
            if curve is None:
                raise Rejected("invalid_selection", message="选区范围内没有有效数据。")
            curves.append(curve)
            safe.append({
                "selection_id": str(selection_id),
                "point_count": int(curve["point_count"]),
                "voxel_count": int(curve["voxel_count"]),
                "xlabel": curve["xlabel"],
                "x_range": curve["x_range"],
                "y_range": curve["y_range"],
            })
        register = bool(args.get("register", False))
        result_page_id: Optional[str] = None
        if register:
            request_id = str(args.get("request_id") or "")
            if not request_id:
                raise invalid("request_id", "登记结果页需要唯一请求 ID")
            first = curves[0]
            overlay = []
            for index, item in enumerate(curves[1:]):
                clone = dict(item)
                clone["curve_kind"] = "edc_curve"
                clone["palette_slot"] = index + 1
                clone["is_base"] = False
                overlay.append(clone)
            base = {
                "curve_kind": "edc_curve",
                "curve_id": first["curve_id"],
                "title": first["title"],
                "source_title": first["source_title"],
                "label": first["label"],
                "xlabel": first["xlabel"],
                "x_axis_key": "E",
                "x_data": first["x_data"],
                "y_data": first["y_data"],
                "is_base": True,
                "palette_slot": 0,
            }
            page_params = {
                "base_curve": base,
                "overlay_curves": overlay,
                "source_page_id": page_id,
                "source_page_kind": (str(getattr(page, "page_kind", "") or "").split(":", 1)[-1]),
                "source_title": first["source_title"],
                "curve_metadata": [
                    {"selection_id": entry["selection_id"], "label": entry.get("label") or ""}
                    for entry in (by_id[selection_id] for selection_id in ids)
                ],
                "xlabel": first["xlabel"],
                "x_axis_key": "E",
            }
            page_title = f"选区 EDC · {getattr(page, 'title', '')}"[:60]
            if not page_title.strip(" ·"):
                page_title = "选区 EDC"
            receipt = runtime.workspace.create_page(
                "builtin:edc_curve",
                source_id=source_id or None,
                params=page_params,
                title=page_title,
                open_view=False,
                activate=False,
            )
            payload = _receipt_dict(receipt)
            if not payload.get("ok"):
                return failure(str(payload.get("code") or "action_failed"),
                               message=str(payload.get("message") or "创建 EDC 结果页失败。"))
            result_page_id = str(payload.get("page_id") or "")
        energy_axis = meta.get("E", {})
        return {
            "ok": True,
            "source_id": source_id,
            "page_id": page_id,
            "revision": revision,
            "result_page_id": result_page_id,
            "curves": safe,
            "energy": {
                "label": energy_axis.get("label", "E"),
                "unit": energy_axis.get("unit", ""),
                "size": int(values["E"].size),
            },
        }

    request_id = str(args.get("request_id") or "")
    return _idempotent(runtime, request_id, args, _compute)


__all__ = [
    "observe_plot", "measure", "preview", "commit_result",
    "inspect_controls", "operate_control", "run_selection_edc",
]
