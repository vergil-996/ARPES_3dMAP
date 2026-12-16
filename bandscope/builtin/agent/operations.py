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
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure

from bandscope.core.crop_model import CropSelection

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


def _canonical(snapshot: Any) -> Tuple[np.ndarray, List[Tuple[str, np.ndarray]], Dict[str, Any]]:
    """Return (data canonical, ordered (role, values) by array dim, axis metadata)."""
    arr = np.asarray(getattr(snapshot, "array", np.asarray([])), dtype=np.float64)
    kind = kind_value(snapshot)
    axes = list(getattr(snapshot, "axes", ()) or ())
    meta: Dict[str, Any] = {}
    if kind == "1d":
        values = np.asarray(getattr(axes[0], "values", np.arange(arr.size)), dtype=np.float64).reshape(-1) if axes else np.arange(arr.size, dtype=np.float64)
        if axes:
            meta["E"] = {"label": _axis_label(axes[0], "E"), "unit": str(getattr(axes[0], "unit", "") or "")}
        return arr.reshape(-1), [("E", values)], meta
    if kind == "2d":
        x_axis = axes[0] if len(axes) > 0 else None
        y_axis = axes[1] if len(axes) > 1 else None
        x_values = np.asarray(getattr(x_axis, "values", np.arange(arr.shape[1])), dtype=np.float64).reshape(-1)
        y_values = np.asarray(getattr(y_axis, "values", np.arange(arr.shape[0])), dtype=np.float64).reshape(-1)
        if arr.ndim != 2:
            raise Rejected("input_unavailable", reason="rank_mismatch")
        data = np.ascontiguousarray(arr.T, dtype=np.float64)
        if data.shape != (x_values.size, y_values.size):
            x_values = np.arange(data.shape[0], dtype=np.float64)
            y_values = np.arange(data.shape[1], dtype=np.float64)
        meta["X"] = {"label": _axis_label(x_axis, "X") if x_axis else "X",
                     "unit": str(getattr(x_axis, "unit", "") or "") if x_axis else ""}
        meta["Y"] = {"label": _axis_label(y_axis, "Y") if y_axis else "Y",
                     "unit": str(getattr(y_axis, "unit", "") or "") if y_axis else ""}
        return data, [("X", x_values), ("Y", y_values)], meta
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
        mask &= region.reshape(shape)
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
    png, panels, metadata = render_snapshot_plot(
        snapshot, title=str(getattr(page, "title", "") or ""), args=args, previous=previous, flip=flip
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


def measure(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    operation = str(args.get("operation") or "")
    if operation not in ("stats", "profile", "peaks", "map", "scan"):
        raise invalid("operation", "stats / profile / peaks / map / scan")
    if args.get("image_id"):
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
        snapshot = _snapshot(runtime, page_id)
        coords = snapshot_coords(snapshot)
        selected = panel.locate(coords, args["region"])
        # 图上定位以面板两轴索引范围为准，限制在当前面板窗口内。
        ranges = dict(args.get("ranges") or {})
        ranges[panel.axes[0]] = [selected[0][0], selected[0][1]]
        ranges[panel.axes[1]] = [selected[1][0], selected[1][1]]
        args = dict(args, ranges=ranges, units="index")
        args.pop("boxes", None)
    if args.get("boxes") and args.get("units", "index") != "index":
        raise invalid("image_id", "图上标记不能与物理坐标或 boxes 混用")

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

    snapshot = _snapshot(runtime, page_id)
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
        low_index, high_index = int(above.min()), int(above.max()) if above.size else (peak_index, peak_index)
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
        axis_index = roles.index(axis)
        other_indices = tuple(i for i in range(data.ndim) if i != axis_index)
        desired = args.get("extrema") or "max"
        valid_any = np.any(np.isfinite(masked), axis=axis_index)
        summed = np.nansum(masked, axis=axis_index, dtype=np.float64)
        projection = np.where(valid_any, summed, np.nan)
        remaining_roles = [roles[i] for i in other_indices]
        peaks_out: List[Dict[str, Any]] = []
        if projection.ndim == 1:
            candidates_1d = []
            for index in range(projection.size):
                value = projection[index]
                if not np.isfinite(value):
                    continue
                left = projection[index - 1] if index > 0 else np.nan
                right = projection[index + 1] if index + 1 < projection.size else np.nan
                test_left = np.isfinite(left) and ((value >= left) if desired != "min" else (value <= left))
                test_right = np.isfinite(right) and ((value >= right) if desired != "min" else (value <= right))
                if (not np.isfinite(left) or test_left) and (not np.isfinite(right) or test_right):
                    candidates_1d.append((float(value), index))
            candidates_1d.sort(reverse=(desired != "min"))
            for value, index in candidates_1d[:12]:
                peaks_out.append({
                    "value": value,
                    "indices": {remaining_roles[0]: int(index)},
                    "coordinates": {remaining_roles[0]: float(values[remaining_roles[0]][index])},
                })
        else:
            rows, cols = projection.shape[:2]
            candidates_2d = []
            for r in range(rows):
                for c in range(cols):
                    value = projection[r, c]
                    if not np.isfinite(value):
                        continue
                    neighbours = []
                    for dr in (-1, 0, 1):
                        for dc in (-1, 0, 1):
                            if dr == 0 and dc == 0:
                                continue
                            rr, cc = r + dr, c + dc
                            if 0 <= rr < rows and 0 <= cc < cols and np.isfinite(projection[rr, cc]):
                                neighbours.append(float(projection[rr, cc]))
                    if desired == "min":
                        if all(value <= item for item in neighbours):
                            candidates_2d.append((float(value), r, c))
                    else:
                        if all(value >= item for item in neighbours):
                            candidates_2d.append((float(value), r, c))
            candidates_2d.sort(reverse=(desired != "min"))
            for value, r, c in candidates_2d[:12]:
                entry = {"value": float(value), "indices": {}, "coordinates": {}}
                for dim_pos, role in enumerate(remaining_roles[:2]):
                    idx = (r, c)[dim_pos]
                    entry["indices"][role] = int(idx)
                    entry["coordinates"][role] = float(values[role][idx])
                peaks_out.append(entry)
        measured.update({"axis": axis, "extrema": args.get("extrema") or "max",
                         "peaks": peaks_out, "count": len(peaks_out)})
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
                "x_axis_key": "delay",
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
    controls: List[Dict[str, Any]] = []
    if section in ("main", "denoise"):
        for key in sorted(params):
            if section == "denoise" and "denoise" not in str(key).lower():
                continue
            controls.append(_map_ui_control(str(key), params[key], section=section))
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
        dim = roles.index(role)
        keep = (values[role] >= low) & (values[role] <= high)
        reshape = [1] * len(shape)
        reshape[dim] = keep.size
        mask &= keep.reshape(reshape)
    return mask


def _edc_curve_for_box(data: np.ndarray, ordered: List[Tuple[str, np.ndarray]],
                       mask: np.ndarray, *, page_title: str, label: str, curve_id: str) -> Optional[Dict[str, Any]]:
    roles = [role for role, _ in ordered]
    if "E" not in roles:
        return None
    values = {role: vals for role, vals in ordered}
    e_index = roles.index("E")
    other = tuple(i for i in range(data.ndim) if i != e_index)
    masked = np.where(mask, data, np.nan)
    if not np.any(np.isfinite(masked)):
        return None
    valid_any = np.any(np.isfinite(masked), axis=other)
    summed = np.nansum(masked, axis=other, dtype=np.float64)
    y = np.where(valid_any, summed, np.nan)
    x = values["E"]
    return {
        "curve_kind": "edc_curve",
        "curve_id": curve_id,
        "title": page_title or "EDC",
        "source_title": page_title or "",
        "label": label,
        "xlabel": "Energy (eV)",
        "x_axis_key": "E",
        "x_data": [float(v) if np.isfinite(v) else None for v in x.tolist()],
        "y_data": [float(v) if np.isfinite(v) else None for v in y.tolist()],
        "point_count": int(np.count_nonzero(mask)),
        "x_range": [float(np.min(x)), float(np.max(x))] if x.size else None,
        "y_range": [float(np.nanmin(y)), float(np.nanmax(y))] if np.any(np.isfinite(y)) else None,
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
    snapshot = _snapshot(runtime, page_id)
    data, ordered, meta = _canonical(snapshot)
    roles = [role for role, _ in ordered]
    values = {role: vals for role, vals in ordered}
    if data.ndim != 3 or "E" not in roles:
        raise Rejected("unsupported_page_kind", message="选区 EDC 需要包含能量轴的三维页面快照。")
    if roles != list(SPATIAL_KEYS):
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
            mask = _box_mask(box, roles, values, tuple(data.shape))
            curve = _edc_curve_for_box(
                data, ordered, mask, page_title=str(getattr(page, "title", "") or ""),
                label=entry.get("label") or f"Z{selection_id}",
                curve_id=f"selection:{selection_id}",
            )
            if curve is None:
                raise Rejected("invalid_selection", message="选区范围内没有有效数据。")
            curves.append(curve)
            safe.append({
                "selection_id": str(selection_id),
                "point_count": int(curve["point_count"]),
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
