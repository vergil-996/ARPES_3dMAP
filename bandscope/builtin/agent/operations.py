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

import hashlib
import json
import time
import uuid
import weakref
from copy import deepcopy
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np
from matplotlib.figure import Figure
from scipy.ndimage import rotate as _ndimage_rotate

from bandscope.core.crop_model import (
    CropSelection,
    apply_crop_regions,
    index_interval,
    selection_grid_mask,
)
from bandscope.core.rotation_geometry import xy_canvas_mask

from .jobs import JobCancelled, cancel_requested
from .plot import (
    Panel,
    PLANE_NORMAL,
    SPATIAL_KEYS,
    kind_value,
    render_figure_png,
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


_SCENE_OWNER = "builtin.display_controls"


def page_provider(runtime: Any, requested: Any) -> Any:
    """Resolve the first registration, as workspace.create_page does."""
    from bandscope.contracts.services import EXT_PAGE_TYPES

    ctx = getattr(runtime, "ctx", None)
    providers = ctx.contributions(EXT_PAGE_TYPES) if ctx is not None else ()
    return next((p for p in providers or () if getattr(p, "page_kind", None) == requested), None)


def scene_provider(runtime: Any, page_kind: Any) -> Any:
    """A declared capability alone cannot waive authorization. Check the provider identity."""
    if not isinstance(page_kind, str) or not page_kind:
        return None
    try:
        provider = page_provider(runtime, page_kind)
        if (getattr(provider, "declarative_scene_3d", False) is not True
                or getattr(provider, "requires_source", True) is not False):
            return None
        service = runtime.ctx.get_service("builtin.display_controls.state", required=False)
        owns = getattr(service, "owns_scene_provider", None)
        return provider if callable(owns) and owns(provider) is True else None
    except Exception:
        # Missing or unloaded providers can never waive the active-source check.
        return None


def is_scene(runtime: Any, page: Any) -> bool:
    return (getattr(page, "owner_plugin_id", None) == _SCENE_OWNER
            and scene_provider(runtime, getattr(page, "page_kind", None)) is not None)


def scene_summary(page: Any) -> Dict[str, Any]:
    """Describe the saved scene without sending mesh buffers back to the model."""
    scene = _page_params(page).get("scene") or {}
    objects = scene.get("objects", ())
    counts: Dict[str, int] = {}
    for item in objects:
        kind = item["type"]
        count = (item.get("repeat") or {}).get("count", 1)
        counts[kind] = counts.get(kind, 0) + count
    return {
        "object_count": len(objects), "instance_count": sum(counts.values()),
        "types": counts, "camera": scene.get("camera") or "auto",
    }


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
    resolve = getattr(runtime, "target_page_id", None)
    if callable(resolve):
        page_id = resolve(args, session)
    else:
        page_id = str(args.get("page_id") or "").strip()
        if not page_id and session is not None and isinstance(getattr(session, "target", None), Mapping):
            page_id = str(session.target.get("page_id") or "").strip()
        if not page_id:
            page_id = (_current_display(runtime) or {}).get("page_id")
    if not page_id:
        raise Rejected("page_not_found", message="当前没有可操作的页面。")
    allowed = getattr(runtime, "can_access_page", None)
    call = tool_dispatch.current_call_context()
    if allowed and not allowed(session, page_id, caller=call.caller if call else "agent",
                               task_id=call.task_id if call else ""):
        raise Rejected("not_authorized", field="page_id", executed=False,
                       reason="page_not_granted" if args.get("page_id") else "implicit_target_not_granted",
                       next_action="请用 get_workspace 核对可用页面，明确传入已授权的 page_id。")
    page = workspace.get_page(page_id)
    if page is None:
        raise Rejected("page_not_found", message=f"找不到页面 {page_id}。")
    source_id = str(getattr(page, "source_id", None) or "")
    requested_source = str(args.get("source_id") or "").strip()
    if requested_source and requested_source != source_id:
        raise Rejected("stale_target", field="source_id", reason="source_page_mismatch", executed=False,
                       next_action="请在 get_workspace 核对同一页面的 source_id 和 page_id，不要切换当前焦点。")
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


def _rank_matches(snapshot: Any) -> bool:
    array = getattr(snapshot, "array", None)
    rank = {"1d": 1, "2d": 2, "3d": 3, "4d": 4}.get(kind_value(snapshot))
    return rank is not None and np.ndim(array) == rank


def page_snapshot_compatible(page: Any, snapshot: Any) -> bool:
    """A render model is not necessarily a page snapshot. Never borrow another page's data."""
    if page is None or snapshot is None or not _rank_matches(snapshot):
        return False
    pid = getattr(snapshot, "page_id", None)
    sid = getattr(snapshot, "source_id", None)
    return ((not pid or pid == getattr(page, "page_id", None))
            and (not sid or sid == getattr(page, "source_id", None)))


def _validate_snapshot(page: Any, snapshot: Any) -> None:
    if not page_snapshot_compatible(page, snapshot):
        if snapshot is not None and not _rank_matches(snapshot):
            raise Rejected("input_unavailable", reason="rank_mismatch", field="page_id", executed=False,
                           message="目标页未提供与页型一致的单个数值快照。",
                           next_action="请用 describe_page 核对同页的快照类型与维数。多曲线可按页导出，"
                                       "单条曲线或二维结果可用对应 page_id 观察，不要切换到其他活动页。")
        raise Rejected("stale_target", reason="snapshot_target_mismatch", field="page_id", executed=False,
                       next_action="快照与目标不一致，请用 describe_page 重新核对同一 page_id。")


def _snapshot(runtime: Any, page_id: str) -> Any:
    snapshot, _view_id = runtime._snapshot_for_page(page_id)
    if snapshot is None:
        raise Rejected("input_unavailable", reason="page_snapshot_unavailable", field="page_id", executed=False,
                       next_action="请用 describe_page 检查该页的 snapshot.available 和页型。无单个数值快照的页面"
                                   "可用对应页型的导出工具，勿套用其他页面的版本或视图。")
    page = runtime.workspace.get_page(page_id)
    if not page_snapshot_compatible(page, snapshot):
        # A provider may have returned Curve/Map2D or a cached, stale canvas snapshot.
        # Only core.data can turn these into a correctly ordered page-scoped snapshot.
        try:
            current = runtime.data.capture_view_data(page_id=page_id, scope="displayed_current")
        except Exception:
            current = None
        if getattr(current, "page_id", None) == page_id and page_snapshot_compatible(page, current):
            return current
        _validate_snapshot(page, snapshot)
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


def _receipt_scope(runtime, call, identity):
    session = runtime._sessions.get(call.session_id) if call and call.caller == "agent" else None
    task_id = call.task_id if call else ""
    if session is not None and not task_id:
        grant_key = runtime._task_grant_key(session)
        task_id = grant_key[1] if grant_key else ""
    export_scope = None
    if session is not None and identity.get("tool") in ("export_1d", "export_map"):
        page = runtime.workspace.get_page(identity["params"]["page_id"])
        source = getattr(page, "source_id", None)
        export_scope = (runtime.auth_generation, source, runtime._source_revocations.get((session.id, source), 0),
                        getattr(runtime, "export_generation", 0))
    return task_id, getattr(session, "recipient_key", ""), export_scope


def finished_export_receipt(runtime, session, call, name, args):
    """Look up an exact successful export only. No dispatch, authorization dialog, or reservation."""
    from bandscope.contracts.agent import AuthorizationClass

    if (name not in ("export_1d", "export_map") or not isinstance(args, Mapping)
            or call.caller != "agent" or call.mcp_grant is not None or not call.task_id
            or session.id != call.session_id or runtime._sessions.get(session.id) is not session
            or runtime._closed or runtime.export_dir is None or getattr(runtime.config, "chat_only", False)
            or cancel_requested(call.cancel_token) or not args.get("page_id") or not args.get("request_id")):
        return None
    try:
        if not runtime.auth.decide(AuthorizationClass.EXPORT).allowed:
            return None
        runtime._check_tool_sources(session, name, args, caller=call.caller, task_id=call.task_id)
        if runtime.workspace.get_page(args["page_id"]) is None:
            return None
        identity = {"tool": name, "params": dict(args), "directory": str(runtime.export_dir)}
        scope = _receipt_scope(runtime, call, identity)
        digest = fingerprint(identity)
        access = runtime._action_access()
        revision = access.revision() if access is not None else None
        key = ("operation", call.caller, session.id, str(args["request_id"]).strip())
        with runtime._request_lock:
            entry = runtime._request_cache.get(key)
            if entry is None:
                return None
            old_digest, owner, provider, old_revision, old_scope, result = entry
            if (provider is not None or old_digest != digest or owner != call.caller_id
                    or old_revision != revision or old_scope != scope
                    or not result.get("ok") or not result.get("executed") or result.get("partial")):
                return None
            receipt = dict(result)
        if receipt.get("export_digest"):
            return runtime._reuse_export(receipt)
        return dict(receipt, reused=True, executed=False, message="已核对历史导出回执，本次未重新导出。")
    except Exception:
        # An unavailable permission check or incomplete identity cannot revive a stopped task.
        return None


def _idempotent(runtime: Any, request_id: Any, args: Mapping[str, Any], fn: Any,
                *, instance: Any = None) -> Dict[str, Any]:
    """Keep a per-session write receipt. Never replay a prior connection's result."""
    rid = str(request_id or "").strip()
    if not rid:
        return fn()
    call = tool_dispatch.current_call_context()
    sid = call.session_id if call else ""
    channel = call.caller if call else "agent"
    caller = call.caller_id if call else channel
    # Keep the key stable across tasks. A task-local key would execute the same
    # side effect twice. Scope the receipt so a new task cannot report an old value.
    scope = _receipt_scope(runtime, call, args)
    key = ("operation", channel, sid, rid)
    digest = fingerprint(dict(args))
    cache = runtime._request_cache
    guard = runtime._request_lock
    access = runtime._action_access()
    # The top-level tool can remain visible while an algorithm used below it is
    # revoked or replaced. Never hand out a task reference across that boundary.
    revision = access.revision() if access is not None else None
    # Avoid keeping an unloaded provider and its widgets alive via a bound handler.
    try:
        reference = weakref.ref(instance) if instance is not None else None
    except TypeError:
        reference = lambda: instance
    unknown = failure("write_unknown", message="写入可能已执行，请先回读目标核对，不要自动重试。",
                      retryable=False)
    with guard:
        previous = cache.get(key)
        if previous is not None:
            old_digest, owner, provider, old_revision, old_scope, result = previous
            if owner != caller or old_revision != revision or (provider() if provider else None) is not instance:
                return unknown
            if old_scope != scope:
                if result.get("error_code") == "write_unknown":
                    return unknown
                return failure("request_conflict", reason="request_scope_changed", field="request_id",
                               executed=False, retryable=False,
                               message="该请求号的任务、接收方或导出授权已变化，本次未重新执行。",
                               next_action="请先回读当前目标，核对历史操作是否已完成。不要自动换号重试。")
            if old_digest != digest:
                return failure("request_conflict", message="request_id 已用于不同参数。", executed=False)
            if (not result.get("ok") or not result.get("export_digest")
                    or not args.get("directory") or channel != "agent"):
                return dict(result)
            historical = dict(result)
        else:
            # Reserve before invoking Qt or plugin code, which may re-enter the dispatcher.
            cache[key] = (digest, caller, reference, revision, scope, unknown)
    if previous is not None:
        # Reading a large export must not hold up other sessions' receipt lookups.
        verified = runtime._reuse_export(historical)
        # A direct client re-sending a request number expects the original
        # receipt. A new chat tool call also needs its own execution status.
        if verified.get("ok") and not getattr(call, "call_id", ""):
            return historical
        return verified
    try:
        result = fn()
    except Rejected:
        with guard:
            cache.pop(key, None)
        raise
    except Exception:
        return unknown
    with guard:
        if (result.get("ok") or result.get("partial") or result.get("saved_files")
                or result.get("page_registered") or result.get("executed") is True):
            cache[key] = (digest, caller, reference, revision, scope, dict(result))
        elif result.get("error_code") != "write_unknown":
            cache.pop(key, None)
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


from . import tool_dispatch


def _caller_id(runtime: Any) -> str:
    return tool_dispatch.effective_caller_id(runtime)


def _session_id(session: Any) -> str:
    if session is None:
        return ""
    return str(getattr(session, "id", "") or "")


def _check_ref_owner(ref: Mapping[str, Any], runtime: Any, session: Any, kind_label: str = "引用") -> None:
    expected_caller = str(ref.get("caller_id") or "")
    expected_session = str(ref.get("session_id") or "")
    actual_caller = _caller_id(runtime)
    actual_session = _session_id(session)
    if (expected_caller and expected_caller != actual_caller) or (expected_session and expected_session != actual_session):
        raise Rejected(
            "not_authorized",
            reason="reference_owner_mismatch",
            executed=False,
            message=f"无权访问其他会话或连接的{kind_label}。",
            next_action=f"请在当前会话重新生成{kind_label}后再操作。",
        )


def _coords_digest(ordered: Sequence[Tuple[str, np.ndarray]]) -> str:
    h = hashlib.sha256()
    for role, vals in ordered:
        arr = np.ascontiguousarray(np.asarray(vals, dtype=np.float64).reshape(-1))
        h.update(str(role).encode("utf-8"))
        h.update(b"\0")
        h.update(str(arr.size).encode("ascii"))
        h.update(b"\0")
        h.update(arr.tobytes())
        h.update(b"\0")
    return h.hexdigest()[:24]


def _axis_order_info(values: np.ndarray) -> Tuple[str, bool, bool]:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    if arr.size == 0:
        return "empty", False, False
    if not bool(np.isfinite(arr).all()):
        return "non_finite", False, False
    if arr.size == 1:
        return "singleton", True, True
    diffs = np.diff(arr)
    if np.all(diffs > 0):
        order, mono = "ascending", True
    elif np.all(diffs < 0):
        order, mono = "descending", True
    elif np.all(diffs == 0):
        return "constant", False, True
    else:
        return "non_monotonic", False, False
    scale = max(1.0, float(np.max(np.abs(diffs))))
    uniform = bool(np.allclose(diffs, diffs[0], rtol=1e-4, atol=1e-9 * scale))
    return order, mono, uniform


def _build_axis_meta(axis: Any, role: str, values: np.ndarray, expected_size: int) -> Tuple[np.ndarray, Dict[str, Any]]:
    raw_attr = getattr(axis, "values", None) if axis is not None else None
    declared_unit = str(getattr(axis, "unit", "") or "").strip() if axis is not None else ""
    label = _axis_label(axis, role) if axis is not None else role
    is_flipped = bool(getattr(axis, "is_flipped_display", False)) if axis is not None else False
    preset_source = getattr(axis, "_source", None) if axis is not None else None
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    size_ok = (axis is not None and raw_attr is not None and arr.size == int(expected_size))
    if not size_ok:
        effective = np.arange(int(expected_size), dtype=np.float64)
        source = "length_mismatch" if (axis is not None and raw_attr is not None) else "index"
        unit = ""
        physical_selectable = False
        order, mono, uniform = _axis_order_info(effective)
        if source == "length_mismatch" and declared_unit and label.endswith(f"({declared_unit})"):
            label = str(getattr(axis, "label", "") or role).strip() or role
    else:
        effective = arr
        all_finite = effective.size > 0 and bool(np.isfinite(effective).all())
        order, mono, uniform = _axis_order_info(effective)
        if preset_source in ("index", "length_mismatch", "non_finite", "uncalibrated", "axis"):
            source = str(preset_source)
        elif not all_finite:
            source = "non_finite"
        elif declared_unit:
            source = "axis"
        else:
            source = "uncalibrated"
        unit = declared_unit if source == "axis" else (declared_unit if source == "non_finite" else "")
        physical_selectable = bool(source == "axis" and all_finite and declared_unit)
    meta = {
        "role": role,
        "label": label,
        "unit": unit,
        "declared_unit": declared_unit,
        "source": source,
        "length": int(effective.size),
        "order": order,
        "is_monotonic": bool(mono),
        "is_uniform": bool(uniform),
        "is_flipped_display": is_flipped,
        "physical_selectable": physical_selectable,
    }
    return effective, meta


def _check_physical_selectable(role: str, meta: Optional[Mapping[str, Any]], field: str) -> None:
    info = meta.get(role) if isinstance(meta, Mapping) else None
    if not isinstance(info, Mapping):
        raise Rejected(
            "invalid_arguments", reason="uncalibrated_axis", field=field, executed=False,
            axis=role, message=f"轴 {role} 缺少有效物理定标，不能按 physical 范围选择。",
            next_action=f"请将 units 改为 index 使用索引范围，或先为 {role} 轴完成有效物理定标。",
        )
    if not info.get("physical_selectable"):
        src = str(info.get("source") or "index")
        reason_map = {
            "uncalibrated": "缺少物理单位",
            "length_mismatch": "坐标长度与数组不匹配，已退回索引",
            "non_finite": "坐标含非有限值（NaN/Inf）",
            "index": "当前仅为索引坐标",
        }
        detail = reason_map.get(src, "坐标不可用于物理范围选择")
        raise Rejected(
            "invalid_arguments", reason="uncalibrated_axis", field=field, executed=False,
            axis=role, coordinate_source=src,
            message=f"轴 {role} {detail}，拒绝物理范围选择。",
            next_action=f"请改用 units='index' 按索引选取 {role} 轴，不要把索引当作物理坐标。",
        )


def _snapshot_data_generation(snapshot: Any) -> int:
    try:
        return int(getattr(snapshot, "data_generation", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _snapshot_frame_info(snapshot: Any) -> Tuple[Optional[int], Optional[List[float]]]:
    fi = getattr(snapshot, "frame_index", None)
    frame_index = int(fi) if isinstance(fi, int) and not isinstance(fi, bool) else None
    ti = getattr(snapshot, "time_interval", None)
    time_interval: Optional[List[float]] = None
    if isinstance(ti, (list, tuple)) and len(ti) == 2:
        try:
            time_interval = [float(ti[0]), float(ti[1])]
        except (TypeError, ValueError):
            time_interval = None
    return frame_index, time_interval


def array_axis_order(snapshot: Any, ndim: int) -> Tuple[int, ...]:
    """Map each storage dimension to its axis. Legacy image snapshots use row, column."""
    meta = getattr(snapshot, "metadata", None)
    order = meta.get("array_axis_order") if isinstance(meta, Mapping) else None
    if order is None:
        return (1, 0) if ndim == 2 and kind_value(snapshot) == "2d" else tuple(range(ndim))
    if isinstance(order, (list, tuple)):
        order = tuple(order)
        if ndim == 4 and len(order) == 3:
            order += (3,)
        if (all(type(i) is int for i in order) and sorted(order) == list(range(ndim))
                and (ndim != 4 or order[-1] == 3)):
            return order
    raise Rejected("input_unavailable", reason="invalid_array_axis_order")


def arrays_in_axis_order(snapshot: Any) -> Tuple[np.ndarray, Optional[np.ndarray]]:
    """Keep data and quality mask together, including a shared 3D mask on a scan."""
    data = np.asarray(snapshot.array)
    raw = getattr(snapshot, "mask", None)
    mask = None if raw is None else np.asarray(raw, dtype=bool)
    if mask is not None and mask.shape != data.shape:
        if data.ndim == 4 and mask.shape == data.shape[:3]:
            mask = np.broadcast_to(mask[..., None], data.shape)
        else:
            raise Rejected("input_unavailable", reason="mask_shape_mismatch")
    order = array_axis_order(snapshot, data.ndim)
    if order != tuple(range(data.ndim)):
        dims = np.argsort(order)
        data = data.transpose(dims)
        if mask is not None:
            mask = mask.transpose(dims)
    return data, mask


def _canonical(snapshot: Any) -> Tuple[np.ndarray, List[Tuple[str, np.ndarray]], Dict[str, Any]]:
    """Return (data canonical, ordered (role, values) by array dim, axis metadata)."""
    if not _rank_matches(snapshot):
        raise Rejected("input_unavailable", reason="rank_mismatch", executed=False,
                       next_action="请用 describe_page 核对同页的快照类型与维数，避免把多维数组展平为曲线。")
    raw, valid = arrays_in_axis_order(snapshot)
    arr = np.asarray(raw, dtype=np.float64)
    kind = kind_value(snapshot)
    if arr.ndim == 4:
        frame = getattr(snapshot, "frame_index", None)
        frame = 0 if frame is None else frame
        if not isinstance(frame, (int, np.integer)) or not 0 <= frame < arr.shape[-1]:
            raise Rejected("input_unavailable", reason="invalid_frame_index")
        arr = arr[..., frame]
        if valid is not None:
            valid = valid[..., frame]
    if valid is not None:
        arr = np.where(valid, arr, np.nan)
    axes = list(getattr(snapshot, "axes", ()) or ())
    meta: Dict[str, Any] = {}
    if kind == "1d":
        axis = axes[0] if axes else None
        role = _axis_role(axis, "E")
        raw_vals = (np.asarray(getattr(axis, "values", np.arange(arr.size)), dtype=np.float64).reshape(-1)
                    if axis is not None else np.arange(arr.size, dtype=np.float64))
        values, axis_meta = _build_axis_meta(axis, role, raw_vals, int(arr.size))
        meta[role] = axis_meta
        if role != "E":
            _, fallback_meta = _build_axis_meta(None, "E", np.asarray([0.0]), 1)
            meta.setdefault("E", fallback_meta)
        return arr, [(role, values)], meta
    if kind == "2d":
        x_axis = axes[0] if len(axes) > 0 else None
        y_axis = axes[1] if len(axes) > 1 else None
        x_role = _axis_role(x_axis, "X")
        y_role = _axis_role(y_axis, "Y")
        if x_role == y_role:
            x_role, y_role = "X", "Y"
        roles = [x_role, y_role]
        x_raw = np.asarray(getattr(x_axis, "values", np.arange(arr.shape[0])), dtype=np.float64).reshape(-1)
        y_raw = np.asarray(getattr(y_axis, "values", np.arange(arr.shape[1])), dtype=np.float64).reshape(-1)
        data = np.ascontiguousarray(arr, dtype=np.float64)
        x_values, x_meta = _build_axis_meta(x_axis, roles[0], x_raw, int(data.shape[0]))
        y_values, y_meta = _build_axis_meta(y_axis, roles[1], y_raw, int(data.shape[1]))
        ordered: List[Tuple[str, np.ndarray]] = [(roles[0], x_values), (roles[1], y_values)]
        meta_pair = {roles[0]: x_meta, roles[1]: y_meta}
        order = sorted(range(2), key=lambda index: SPATIAL_KEYS.index(ordered[index][0]))
        if order != [0, 1]:
            data = np.ascontiguousarray(np.transpose(data, order), dtype=np.float64)
            ordered = [ordered[index] for index in order]
        for role, _values in ordered:
            meta[role] = meta_pair[role]
        return data, ordered, meta
    by_role: Dict[str, Tuple[int, np.ndarray, Any]] = {}
    for index, axis in enumerate(axes[:3]):
        role = str(getattr(axis, "role", "") or "").strip().upper()
        if role not in SPATIAL_KEYS:
            role = SPATIAL_KEYS[index]
        raw_vals = np.asarray(getattr(axis, "values", np.arange(arr.shape[index])), dtype=np.float64).reshape(-1)
        by_role.setdefault(role, (index, raw_vals, axis))
    for index, role in enumerate(SPATIAL_KEYS):
        if role not in by_role:
            by_role[role] = (index, np.arange(arr.shape[index], dtype=np.float64), None)
    dims = [by_role[role][0] for role in SPATIAL_KEYS]
    if sorted(dims) == [0, 1, 2] and dims != [0, 1, 2]:
        arr = np.transpose(arr, dims)
    ordered = []
    for role in SPATIAL_KEYS:
        _dim, raw_vals, axis = by_role[role]
        values, axis_meta = _build_axis_meta(axis, role, raw_vals, int(arr.shape[len(ordered)]))
        ordered.append((role, values))
        meta[role] = axis_meta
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


def _crop_valid_values(context: Mapping[str, Any]) -> np.ndarray:
    data = np.asarray(context["data"], dtype=np.float64)
    for key in ("spatial_valid_mask", "canvas_mask"):
        if context.get(key) is not None:
            keep = np.asarray(context[key], dtype=bool)
            if keep.ndim == 2 and data.ndim == 3:
                keep = keep[..., None]
            data = np.where(keep, data, np.nan)
    return data


def _replay_page_view(snapshot: Any, page: Any) -> Tuple[Any, List[Tuple[str, np.ndarray]], Dict[str, Any], float]:
    """Replay page crop_regions and rotation_deg on the captured snapshot.

    Returns (effective snapshot for plot/measure, ordered axis values, axis metadata,
    applied rotation). Rebuild storage when a plot needs canonical image layout
    or invalid samples must be excluded before interpolation.
    """
    data, ordered, meta = _canonical(snapshot)
    params = dict(page) if isinstance(page, Mapping) else _page_params(page)
    rotation = _authoritative_rotation(snapshot, params)
    roles = [role for role, _values in ordered]
    storage = array_axis_order(snapshot, np.ndim(snapshot.array))
    changed = (getattr(snapshot, "mask", None) is not None
               or storage != ((1, 0) if data.ndim == 2 else tuple(range(data.ndim))))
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
        except Exception as exc:
            raise Rejected("input_unavailable", reason="rotation_replay_failed",
                           message="页面旋转条件无法重放：" + str(exc)[:160])

    boxes = _parse_crop_regions(params)
    if boxes and not (isinstance(metadata, Mapping) and metadata.get("crop_applied")):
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
                data = _crop_valid_values(result)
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
                data = _crop_valid_values(result)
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
            is_flipped_display=bool(info.get("is_flipped_display", False)),
            _source=info.get("source"),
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
        mask=np.isfinite(synthetic_array),
        metadata={**(dict(original_metadata) if isinstance(original_metadata, Mapping) else {}),
                  "array_axis_order": (1, 0) if data.ndim == 2 else tuple(range(data.ndim))},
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
                    args: Mapping[str, Any], *, default_roi: Tuple[str, ...] = ("X", "Y"),
                    meta: Optional[Mapping[str, Any]] = None) -> np.ndarray:
    units = str(args.get("units") or "index")
    keep = [np.ones(data.shape[index], dtype=bool) for index in range(data.ndim)]
    ranges = args.get("ranges")
    boxes = args.get("boxes")
    roi_axes = args.get("roi_axes") or [key for key in default_roi if key in roles]
    if boxes:
        if len(roi_axes) != 2 or roi_axes[0] not in roles or roi_axes[1] not in roles or roi_axes[0] == roi_axes[1]:
            raise invalid("roi_axes", "两个不同的可用轴")
        for role in roi_axes:
            if units == "physical" and meta is not None:
                _check_physical_selectable(role, meta, "boxes")
            keep[roles.index(role)][:] = True
    if isinstance(ranges, Mapping):
        replaced = set(roi_axes) if boxes else set()
        for role, bounds in ranges.items():
            if role not in roles:
                raise invalid("ranges", f"当前快照不含轴 {role}")
            if role in replaced:
                continue
            if units == "physical" and meta is not None:
                _check_physical_selectable(role, meta, "ranges")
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


def _selection_evidence(mask: np.ndarray, roles: List[str], values: Dict[str, np.ndarray],
                        meta: Mapping[str, Any], args: Mapping[str, Any],
                        *, default_roi: Tuple[str, ...] = ("X", "Y")) -> Tuple[Dict[str, Any], List[str]]:
    """Summarize actual selected index/coord ranges and clipping warnings."""
    units = str(args.get("units") or "index")
    warnings: List[str] = []
    actual_index_ranges: Dict[str, List[int]] = {}
    actual_coord_ranges: Dict[str, Optional[List[float]]] = {}
    clipped_axes: List[str] = []
    ranges = args.get("ranges") if isinstance(args.get("ranges"), Mapping) else {}
    boxes = list(args.get("boxes") or ())
    roi_axes = list(args.get("roi_axes") or [key for key in default_roi if key in roles])
    replaced = set(roi_axes) if boxes else set()
    for dim, role in enumerate(roles):
        other = tuple(i for i in range(mask.ndim) if i != dim)
        occupied = np.nonzero(np.any(mask, axis=other) if other else mask)[0]
        if not occupied.size:
            continue
        actual_index_ranges[role] = [int(occupied.min()), int(occupied.max())]
        info = meta.get(role) or {}
        if info.get("source") in ("axis", "uncalibrated"):
            coord_vals = values[role][occupied]
            finite = coord_vals[np.isfinite(coord_vals)]
            actual_coord_ranges[role] = [float(finite.min()), float(finite.max())] if finite.size else None
        else:
            actual_coord_ranges[role] = None
        # Clipping check for explicit ranges
        if role in ranges and role not in replaced:
            raw_b = ranges[role]
            if isinstance(raw_b, (list, tuple)) and len(raw_b) == 2:
                lo, hi = sorted((float(raw_b[0]), float(raw_b[1])))
                if units == "index":
                    if lo < 0 or hi > mask.shape[dim] - 1:
                        clipped_axes.append(role)
                else:
                    coord_all = values[role]
                    finite_all = coord_all[np.isfinite(coord_all)]
                    if finite_all.size and (lo < float(finite_all.min()) or hi > float(finite_all.max())):
                        clipped_axes.append(role)
    # Clipping check for boxes
    if boxes and len(roi_axes) == 2 and all(r in roles for r in roi_axes):
        for idx, role in enumerate(roi_axes):
            dim = roles.index(role)
            for box in boxes:
                if not isinstance(box, (list, tuple)) or len(box) != 4:
                    continue
                lo, hi = sorted((float(box[idx * 2]), float(box[idx * 2 + 1])))
                if units == "index":
                    if lo < 0 or hi > mask.shape[dim] - 1:
                        if role not in clipped_axes:
                            clipped_axes.append(role)
                else:
                    finite_all = values[role][np.isfinite(values[role])]
                    if finite_all.size and (lo < float(finite_all.min()) or hi > float(finite_all.max())):
                        if role not in clipped_axes:
                            clipped_axes.append(role)
    box_union_pixels: Optional[int] = None
    if boxes and len(roi_axes) == 2 and all(r in roles for r in roi_axes):
        other = tuple(i for i in range(mask.ndim) if roles[i] not in roi_axes)
        projected = np.any(mask, axis=other) if other else mask
        box_union_pixels = int(np.count_nonzero(projected))
    if clipped_axes:
        warnings.append(f"请求范围超出轴边界，已按实际范围裁剪：{', '.join(clipped_axes)}。")
    selection: Dict[str, Any] = {
        "units": units,
        "requested_ranges": {str(k): [float(v[0]), float(v[1])] for k, v in ranges.items()
                             if isinstance(v, (list, tuple)) and len(v) == 2},
        "requested_boxes": [[float(x) for x in box] for box in boxes if isinstance(box, (list, tuple)) and len(box) == 4],
        "roi_axes": roi_axes if boxes else ([k for k in default_roi if k in roles] if len(roles) >= 2 else roles),
        "layers": [int(x) for x in (args.get("layers") or ())] if args.get("layers") else [],
        "actual_index_ranges": actual_index_ranges,
        "actual_coord_ranges": actual_coord_ranges,
        "grid_shape": [int(s) for s in mask.shape],
        "clipped": bool(clipped_axes),
        "clipped_axes": clipped_axes,
    }
    if box_union_pixels is not None:
        selection["box_union_pixels"] = box_union_pixels
    return selection, warnings


def _build_axes_evidence(meta: Mapping[str, Any], roles: Sequence[str], *, integrated_axes: Sequence[str] = (),
                         retained_axes: Sequence[str] = ()) -> Dict[str, Dict[str, Any]]:
    integ = set(integrated_axes)
    ret = set(retained_axes)
    out: Dict[str, Dict[str, Any]] = {}
    for role in roles:
        info = dict(meta.get(role) or {})
        entry: Dict[str, Any] = {
            "source": str(info.get("source") or "index"),
            "unit": str(info.get("unit") or ""),
            "length": int(info.get("length") or 0),
            "order": str(info.get("order") or ""),
            "is_monotonic": bool(info.get("is_monotonic", False)),
            "is_uniform": bool(info.get("is_uniform", False)),
            "is_flipped_display": bool(info.get("is_flipped_display", False)),
            "physical_selectable": bool(info.get("physical_selectable", False)),
        }
        if role in integ:
            entry["role_in_operation"] = "integrated"
        elif role in ret:
            entry["role_in_operation"] = "retained"
        out[role] = entry
    return out


def _verify_visual_alignment(pointing: Optional[Mapping[str, Any]],
                             actual_index_ranges: Mapping[str, Sequence[int]],
                             roles: Sequence[str], valid: np.ndarray) -> Tuple[str, Dict[str, Any]]:
    if not pointing:
        return "not_used", {"status": "not_used"}
    p_axes = list(pointing.get("axes") or ())
    p_indices = list(pointing.get("indices") or ())
    p_normal = str(pointing.get("normal") or "")
    p_layer = pointing.get("layer")
    if len(p_axes) != 2 or len(p_indices) != 2:
        return "unverifiable", {"status": "unverifiable", "reason": "missing_pointing_geometry"}
    inplane_ok = True
    for role, expected_range in zip(p_axes, p_indices):
        actual = actual_index_ranges.get(role)
        if not actual or len(actual) != 2:
            inplane_ok = False
            break
        if [int(actual[0]), int(actual[1])] != [int(expected_range[0]), int(expected_range[1])]:
            inplane_ok = False
            break
    layer_ok = True
    normal_actual = actual_index_ranges.get(p_normal) if p_normal else None
    valid_layers = []
    if p_normal and p_normal in roles:
        dim = roles.index(p_normal)
        occupied = np.any(valid, axis=tuple(i for i in range(valid.ndim) if i != dim))
        valid_layers = np.flatnonzero(occupied).tolist()
        if p_layer is not None:
            layer_ok = int(p_layer) in valid_layers
        elif pointing.get("layers"):
            low, high = pointing["layers"]
            layer_ok = bool(0 <= low <= high < occupied.size and occupied[low:high + 1].all())
    status = "aligned" if (inplane_ok and layer_ok) else "mismatch"
    info: Dict[str, Any] = {
        "status": status,
        "image_id": pointing.get("image_id"),
        "panel": pointing.get("panel"),
        "region": pointing.get("region"),
        "pointing_axes": p_axes,
        "pointing_indices": p_indices,
        "pointing_normal": p_normal or None,
        "pointing_layer": int(p_layer) if p_layer is not None else None,
        "normal_range": list(normal_actual) if normal_actual else None,
        "valid_layers": valid_layers,
    }
    if not inplane_ok:
        info["reason"] = "inplane_mismatch"
    elif not layer_ok:
        info["reason"] = "layer_out_of_range"
    return status, info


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


def _plot_reference(runtime: Any, image_id: str, page_id: str, revision: str,
                    *, session: Any = None, data_generation: Optional[int] = None) -> Dict[str, Any]:
    refs = getattr(runtime, "_plot_refs", {}) or {}
    reference = refs.get(image_id)
    if reference is None:
        raise Rejected("stale_target", reason="image_expired", field="image_id", executed=False,
                       next_action="图片引用已失效：请重新调用 observe_plot 取图，再按新 image_id 复看。")
    if session is not None or reference.get("caller_id") or reference.get("session_id"):
        _check_ref_owner(reference, runtime, session, "图像引用")
    if str(reference.get("page_id") or "") != str(page_id) or str(reference.get("revision") or "") != str(revision):
        raise Rejected("stale_target", reason="image_expired", field="image_id", executed=False,
                       next_action="原图面板与当前页面版本不匹配：请重新调用 describe_page 核对原页，"
                                   "并按新的 image_id 重新取图，只重试该步骤。")
    if data_generation is not None and reference.get("data_generation") is not None:
        if int(reference.get("data_generation")) != int(data_generation):
            raise Rejected("stale_target", reason="data_generation_changed", field="image_id", executed=False,
                           next_action="数据代次已变更：请重新调用 observe_plot 取图。")
    return reference


def observe_plot(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    provider = (scene_provider(runtime, page.page_kind)
                if getattr(page, "owner_plugin_id", None) == _SCENE_OWNER else None)
    if provider is not None:
        extra = set(args) - {"source_id", "page_id", "revision"}
        if extra:
            raise invalid(sorted(extra)[0], "三维场景只支持整图预览，传 page_id 和可选 revision。")
        from PyQt5.QtCore import QCoreApplication, QThread

        from bandscope.rendering.scene3d import scene_png

        app = QCoreApplication.instance()
        # Serialization can access a live QtInteractor. Worker calls may only
        # re-render the declarative snapshot, never read a widget's camera.
        live = app is not None and QThread.currentThread() == app.thread() and bool(runtime._page_views(page_id))
        scene = provider.serialize_page(page)["scene"] if live else _page_params(page)["scene"]
        png = scene_png(scene, width=1024, height=768)
        image_id = "img-" + uuid.uuid4().hex[:16]
        runtime._images[image_id] = png
        ref = {"image_id": image_id, "page_id": page_id, "source_id": source_id, "revision": revision}
        runtime._plot_refs[image_id] = dict(
            ref, caller_id=_caller_id(runtime), session_id=_session_id(session), panels=(), created=time.time(),
        )
        return dict(ref, ok=True, bytes=len(png), kind=page.page_kind, camera="view" if live else "saved",
                    message="按场景视角重新渲染的整图，不能用作测量快照。")
    snapshot = _snapshot(runtime, page_id)
    snap_gen = _snapshot_data_generation(snapshot)
    snap_frame, snap_interval = _snapshot_frame_info(snapshot)
    snapshot, ordered_plot, _meta, plot_rotation = _replay_page_view(snapshot, page)
    if args.get("flip") is None:
        flip = bool(getattr(snapshot, "e_flipped", False))
    else:
        flip = bool(args.get("flip"))
    previous = None
    if args.get("image_id"):
        reference = _plot_reference(runtime, str(args["image_id"]), page_id, revision,
                                    session=session, data_generation=snap_gen)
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
        "caller_id": _caller_id(runtime),
        "session_id": _session_id(session),
        "page_id": page_id,
        "source_id": source_id,
        "revision": revision,
        "data_generation": snap_gen,
        "frame_index": snap_frame,
        "time_interval": snap_interval,
        "rotation_deg": float(plot_rotation),
        "e_flipped": bool(getattr(snapshot, "e_flipped", False)),
        "coords_digest": _coords_digest(ordered_plot),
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
        region = mask if box is None else mask & _selection_mask(data, roles, values, dict(args, boxes=[box]))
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


@dataclass(frozen=True)
class PreparedMeasurement:
    """Immutable, UI-thread-captured input for numeric ``measure`` operations.

    Contains zero references to live host widgets, runtime, session, or mutable
    page objects.  Multiple measurements in the same read batch share the same
    read-only ``data``, ``ordered``, ``meta``, and ``snap_mask`` objects.
    """

    source_id: str
    page_id: str
    page_title: str
    revision: str
    data_generation: str
    scope_value: str
    kind: str
    frame_index: Any
    time_interval: Any
    rotation_deg: float
    e_flipped: bool
    cropped: bool
    data: np.ndarray
    ordered: Tuple[Tuple[str, np.ndarray], ...]
    meta: Dict[str, Any]
    snap_mask: Optional[np.ndarray]
    pointing_info: Optional[Dict[str, Any]] = None
    shared_bytes: int = 0


def _readonly_snapshot_array(arr: np.ndarray, source_arr: Any = None) -> np.ndarray:
    """Return a read-only view; copy once only if sharing memory with a writable host array."""
    if not arr.flags.writeable:
        return arr
    if source_arr is not None:
        try:
            if np.shares_memory(arr, source_arr):
                copy = np.array(arr, copy=True)
                copy.setflags(write=False)
                return copy
        except Exception:
            copy = np.array(arr, copy=True)
            copy.setflags(write=False)
            return copy
    arr.setflags(write=False)
    return arr


def prepare_numeric_view(
    runtime: Any,
    session: Any,
    args: Mapping[str, Any],
    *,
    captured: Any = None,
    pointing_info: Optional[Dict[str, Any]] = None,
) -> PreparedMeasurement:
    """UI thread: resolve target, validate revision, replay view, and pin immutable arrays."""
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    snapshot = captured if captured is not None else _snapshot(runtime, page_id)
    _validate_snapshot(page, snapshot)
    raw_source = getattr(snapshot, "array", None)
    snap_scope_val = str(getattr(getattr(snapshot, "scope", ""), "value", getattr(snapshot, "scope", "")) or "")
    snap_gen = _snapshot_data_generation(snapshot)
    snap_frame, snap_interval = _snapshot_frame_info(snapshot)
    snap_cropped = bool(_parse_crop_regions(_page_params(page)))
    replayed, _ordered, _meta, applied_rotation = _replay_page_view(snapshot, page)
    data, ordered, meta = _canonical(replayed)
    data = _readonly_snapshot_array(data, raw_source)
    ordered_frozen: List[Tuple[str, np.ndarray]] = []
    for role, vals in ordered:
        v_arr = np.asarray(vals, dtype=np.float64)
        v_arr = _readonly_snapshot_array(v_arr, raw_source)
        ordered_frozen.append((role, v_arr))
    snap_mask = (_readonly_snapshot_array(np.isfinite(data))
                 if getattr(replayed, "mask", None) is not None else None)
    shared_bytes = int(data.nbytes) + (int(snap_mask.nbytes) if snap_mask is not None else 0)
    shared_bytes += sum(int(v.nbytes) for _, v in ordered_frozen)
    return PreparedMeasurement(
        source_id=str(source_id),
        page_id=str(page_id),
        page_title=str(getattr(page, "title", "") or ""),
        revision=str(revision),
        data_generation=str(snap_gen),
        scope_value=snap_scope_val or "displayed_current",
        kind=kind_value(replayed),
        frame_index=snap_frame,
        time_interval=snap_interval,
        rotation_deg=float(applied_rotation),
        e_flipped=bool(getattr(replayed, "e_flipped", False)),
        cropped=snap_cropped,
        data=data,
        ordered=tuple(ordered_frozen),
        meta=json.loads(json.dumps(meta, default=str)) if meta else {},
        snap_mask=snap_mask,
        pointing_info=dict(pointing_info) if pointing_info is not None else None,
        shared_bytes=shared_bytes,
    )


def estimate_measurement_temp_bytes(prepared: PreparedMeasurement, args: Mapping[str, Any]) -> int:
    """Estimate per-item working memory (mask + masked float64 + optional border/map)."""
    n_elems = int(prepared.data.size)
    # bool mask (1B) + float64 masked array (8B) + small headroom
    temp = n_elems * 9 + 64 * 1024
    if str(args.get("operation") or "") == "stats" and args.get("border") is not None:
        temp += n_elems * 10
    return int(max(64 * 1024, temp))


def _check_cancel(cancel_token: Any) -> None:
    if cancel_token is None:
        return
    raiser = getattr(cancel_token, "raise_if_cancelled", None)
    if callable(raiser):
        raiser()
    elif callable(getattr(cancel_token, "is_set", None)) and cancel_token.is_set():
        raise JobCancelled("measurement cancelled")


def compute_numeric_measurement(
    prepared: PreparedMeasurement,
    args: Mapping[str, Any],
    *,
    cancel_token: Any = None,
    progress: Any = None,
) -> Dict[str, Any]:
    """Pure computation on fixed ``PreparedMeasurement``; safe for background threads.

    Must NOT touch Qt, ``runtime``, ``session``, ``page``, ``_measure_results``,
    or allocate a public ``result_id``.
    """
    _check_cancel(cancel_token)
    operation = str(args.get("operation") or "")
    if operation not in ("stats", "profile", "peaks", "map"):
        raise invalid("operation", "stats / profile / peaks / map / scan")
    data = prepared.data
    ordered = list(prepared.ordered)
    meta = prepared.meta
    roles = [role for role, _values in ordered]
    values = {role: vals for role, vals in ordered}
    snap_mask = prepared.snap_mask

    axis = str(args.get("axis") or "E")
    if operation == "peaks":
        if axis not in roles:
            raise invalid("axis", "当前页面缺少该轴")
    if axis not in roles and operation in ("profile", "map", "peaks"):
        raise invalid("axis", f"当前快照不含轴 {axis}；可用：{', '.join(roles)}")
    if operation == "stats" and args.get("axis") is not None:
        raise invalid("axis", "stats 和 scan 请省略 axis")
    if operation in ("profile", "peaks", "map") and args.get("border") is not None:
        raise invalid("border", "背景对照只用于 stats")

    if callable(progress):
        progress(0.15, "筛选测量范围")
    mask = _selection_mask(data, roles, values, args, meta=meta)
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
    if snap_mask is not None and snap_mask.shape == data.shape:
        effective_mask = mask & snap_mask
    else:
        effective_mask = mask
    if not np.any(effective_mask):
        raise Rejected("input_unavailable", reason="empty_range")
    _check_cancel(cancel_token)
    if callable(progress):
        progress(0.4, f"计算 {operation}")
    valid = effective_mask & np.isfinite(data)
    masked = np.where(valid, data, np.nan)
    selected_voxels = int(np.count_nonzero(effective_mask))
    valid_voxels = int(np.count_nonzero(valid))
    if valid_voxels == 0:
        raise Rejected("input_unavailable", reason="empty_range",
                       message="所选范围内没有有效有限值。")
    measured: Dict[str, Any] = {"operation": operation, "units": str(args.get("units") or "index")}
    if args.get("ranges"):
        measured["ranges"] = {str(k): list(v) for k, v in args["ranges"].items()}
    if args.get("boxes"):
        measured["boxes"] = [list(box) for box in args["boxes"]]
    curve = None
    map_payload = None
    border_mask_saved: Optional[np.ndarray] = None
    border_summary_saved: Optional[Dict[str, Any]] = None
    roi_axes_saved: List[str] = []
    integrated_axes: List[str] = []
    retained_axes: List[str] = []
    samples_info: Dict[str, Any] = {}

    if operation == "stats":
        summary = _summary(masked)
        if summary["count"] == 0:
            raise Rejected("input_unavailable", reason="empty_range")
        measured.update(summary)
        integrated_axes = list(roles)
        samples_info = {
            "count_kind": "voxels",
            "selected_count": selected_voxels,
            "valid_count": valid_voxels,
            "excluded_count": int(selected_voxels - valid_voxels),
        }
        if args.get("border") is not None:
            border = max(1, int(args.get("border") or 1))
            roi = list(args.get("roi_axes") or [key for key in ("X", "Y") if key in roles] or roles[:2])
            roi_axes_saved = list(roi)
            if len(roi) == 2 and all(role in roles for role in roi):
                da, db = roles.index(roi[0]), roles.index(roi[1])
                region = np.zeros(data.shape, dtype=bool)
                other_mask = np.ones(data.shape, dtype=bool)
                for dim in range(data.ndim):
                    if dim not in (da, db):
                        active_dim = np.any(effective_mask, axis=tuple(i for i in range(data.ndim) if i != dim))
                        shape = [1] * data.ndim
                        shape[dim] = data.shape[dim]
                        other_mask &= active_dim.reshape(shape)
                if args.get("boxes"):
                    units = str(args.get("units") or "index")
                    for box in args["boxes"]:
                        ka = _range_keep(values[roi[0]], [box[0], box[1]], units)
                        kb = _range_keep(values[roi[1]], [box[2], box[3]], units)
                        idx_a = np.nonzero(ka)[0]
                        idx_b = np.nonzero(kb)[0]
                        if idx_a.size and idx_b.size:
                            a0, a1 = max(0, int(idx_a.min()) - border), min(data.shape[da] - 1, int(idx_a.max()) + border)
                            b0, b1 = max(0, int(idx_b.min()) - border), min(data.shape[db] - 1, int(idx_b.max()) + border)
                            sl = [slice(None)] * data.ndim
                            sl[da] = slice(a0, a1 + 1)
                            sl[db] = slice(b0, b1 + 1)
                            region[tuple(sl)] = True
                    region &= other_mask
                else:
                    idx_per_dim: Dict[int, Tuple[int, int]] = {}
                    for role in roi:
                        dim = roles.index(role)
                        keep = np.nonzero(np.any(effective_mask, axis=tuple(i for i in range(data.ndim) if i != dim)))[0]
                        if keep.size:
                            idx_per_dim[dim] = (max(0, int(keep.min()) - border), min(data.shape[dim] - 1, int(keep.max()) + border))
                    if len(idx_per_dim) == 2:
                        region = other_mask.copy()
                        for dim, (low, high) in idx_per_dim.items():
                            shape = [1] * data.ndim
                            shape[dim] = data.shape[dim]
                            keep_dim = np.zeros(data.shape[dim], dtype=bool)
                            keep_dim[low:high + 1] = True
                            region &= keep_dim.reshape(shape)
                background = region & ~effective_mask
                if snap_mask is not None and snap_mask.shape == data.shape:
                    background &= snap_mask
                bg_values = np.where(background, data, np.nan)
                bg_summary = _summary(bg_values)
                measured["border"] = bg_summary
                border_mask_saved = background.copy()
                border_summary_saved = dict(bg_summary)
        curve = None
    elif operation == "profile":
        axis_index = roles.index(axis)
        other = tuple(i for i in range(data.ndim) if i != axis_index)
        integrated_axes = [roles[i] for i in other]
        retained_axes = [axis]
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
        nonzero = np.flatnonzero(finite & (trace != 0))
        valid_points = int(np.count_nonzero(finite))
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
            "trace": {
                "size": int(trace.size), "minimum": float(np.nanmin(trace)), "maximum": peak_value,
                "valid_points": valid_points,
                "maximum_points": int(np.count_nonzero(finite & (trace == peak_value))),
                "nonzero_points": int(nonzero.size),
                "first_nonzero_coordinate": float(axis_values[nonzero[0]]) if nonzero.size else None,
                "last_nonzero_coordinate": float(axis_values[nonzero[-1]]) if nonzero.size else None,
                "scope": "仅指当前范围内的积分谱，首末按轴采样顺序。非零含负值，中间可有间断。"
                         "peak 只给出一个最大值位置，最大值点数不等于峰个数或非零点数。",
            },
        })
        curve = {"x": axis_values.tolist(), "y": [float(v) if np.isfinite(v) else None for v in trace],
                 "xlabel": meta.get(axis, {}).get("label", axis), "x_axis_key": axis}
        map_payload = None
        samples_info = {
            "count_kind": "curve_points",
            "point_count": int(trace.size),
            "valid_points": valid_points,
            "selected_count": selected_voxels,
            "valid_count": valid_voxels,
            "excluded_count": int(selected_voxels - valid_voxels),
        }
    elif operation == "peaks":
        integrated_axes = [axis]
        retained_axes = [r for r in roles if r != axis]
        measured.update({"axis": axis, "extrema": args.get("extrema") or "max"})
        if args.get("grouped"):
            groups = _grouped_peaks(data, roles, values, axis, args, valid)
            measured.update(groups=groups, count=sum(len(row["peaks"]) for row in groups))
        else:
            peaks_out = _projection_peaks(masked, roles, values, axis, args)
            measured.update(peaks=peaks_out, count=len(peaks_out))
        map_payload = None
        samples_info = {
            "count_kind": "voxels",
            "selected_count": selected_voxels,
            "valid_count": valid_voxels,
            "excluded_count": int(selected_voxels - valid_voxels),
        }
    elif operation == "map":
        axis_index = roles.index(axis)
        other_indices = tuple(i for i in range(data.ndim) if i != axis_index)
        if len(other_indices) < 2:
            raise Rejected("unsupported_page_kind", message="一维数据不能生成投影二维图。")
        integrated_axes = [axis]
        valid_any = np.any(np.isfinite(masked), axis=axis_index)
        summed = np.nansum(masked, axis=axis_index, dtype=np.float64)
        projection = np.where(valid_any, summed, np.nan)
        remaining_roles = [roles[i] for i in other_indices][:2]
        retained_axes = list(remaining_roles)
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
        samples_info = {
            "count_kind": "map_pixels",
            "pixel_count": int(projection.size),
            "valid_pixels": int(finite.size),
            "selected_count": selected_voxels,
            "valid_count": valid_voxels,
            "excluded_count": int(selected_voxels - valid_voxels),
        }

    _check_cancel(cancel_token)
    if callable(progress):
        progress(0.85, "生成证据摘要")
    sel_evidence, warnings = _selection_evidence(effective_mask, roles, values, meta, args)
    for role in roles:
        info = meta.get(role) or {}
        if info.get("source") == "length_mismatch":
            warnings.append(f"轴 {role} 坐标长度与数组不符，已退回索引，不可用于物理范围选择。")
        elif info.get("source") == "non_finite":
            warnings.append(f"轴 {role} 含非有限坐标值，不可用于物理范围选择。")
        elif info.get("order") == "non_monotonic":
            warnings.append(f"轴 {role} 坐标非单调，不支持基于图上位置的唯一反算。")
    visual_status, visual_info = _verify_visual_alignment(
        prepared.pointing_info, sel_evidence["actual_index_ranges"], roles, valid
    )
    if visual_status == "mismatch":
        warnings.append("图上定位区域或法向层与实际数值取样范围不一致。")
    evidence = {
        "target": {
            "source_id": prepared.source_id,
            "page_id": prepared.page_id,
            "revision": prepared.revision,
            "data_generation": prepared.data_generation,
            "scope": prepared.scope_value,
            "kind": prepared.kind,
            "frame_index": prepared.frame_index,
            "time_interval": prepared.time_interval,
            "rotation_deg": float(prepared.rotation_deg),
            "e_flipped": bool(prepared.e_flipped),
            "cropped": bool(prepared.cropped),
        },
        "axes": _build_axes_evidence(meta, roles, integrated_axes=integrated_axes, retained_axes=retained_axes),
        "selection": sel_evidence,
        "samples": samples_info,
        "visual": visual_info,
        "warnings": warnings,
    }
    if operation == "stats" and border_summary_saved is not None:
        evidence["border"] = {
            "roi_axes": roi_axes_saved,
            "count": int(border_summary_saved.get("count") or 0),
            "mean": border_summary_saved.get("mean"),
        }
    internal: Dict[str, Any] = {
        "roles": list(roles),
        "grid_shape": tuple(int(s) for s in data.shape),
        "coords_digest": _coords_digest(ordered),
        "rotation_deg": float(prepared.rotation_deg),
        "e_flipped": bool(prepared.e_flipped),
        "frame_index": prepared.frame_index,
        "time_interval": prepared.time_interval,
        "is_scan": False,
        "mask": effective_mask.copy(),
        "pointing": prepared.pointing_info,
        "visual_status": visual_status,
        "data_generation": prepared.data_generation,
        "roi_axes": roi_axes_saved or list(sel_evidence.get("roi_axes") or ()),
    }
    if operation == "stats":
        internal["mean"] = measured.get("mean")
        internal["total"] = measured.get("total")
        internal["count"] = int(measured.get("count") or 0)
        if border_mask_saved is not None:
            internal["border_mask"] = border_mask_saved
            internal["border_summary"] = border_summary_saved
    if callable(progress):
        progress(1.0, "完成")
    return {
        "operation": operation,
        "units": str(args.get("units") or "index"),
        "curve": curve,
        "map": map_payload,
        "measured": measured,
        "evidence": evidence,
        "axis_info": meta,
        "_internal": internal,
    }


@dataclass(frozen=True)
class _PreparedScan:
    source_id: str
    page_id: str
    page_title: str
    revision: str
    data_generation: str
    snapshot: Any
    rotation_deg: float
    boxes: Tuple[CropSelection, ...]
    pointing_info: Optional[Mapping[str, Any]]


@dataclass(frozen=True)
class DeferredMeasurement:
    """A single pinned read. No live page, session, or Qt objects reach the worker."""
    view: PreparedMeasurement | _PreparedScan
    args: Mapping[str, Any]
    session_id: str
    caller_id: str
    source_revocation: int
    auth_generation: int


def register_numeric_measurement(
    runtime: Any,
    session: Any,
    prepared: PreparedMeasurement | _PreparedScan,
    computed: Mapping[str, Any],
    *,
    caller_id: Optional[str] = None,
    reverify: bool = True,
    approved_once: bool = False,
) -> Dict[str, Any]:
    """UI thread: re-verify authorization/target/generation, allocate ``result_id``, register once."""
    if reverify:
        from bandscope.contracts.agent import AuthorizationClass, AuthorizationDecision
        auth = getattr(runtime, "auth", None)
        if auth is not None:
            decision = auth.decide(AuthorizationClass.READ)
            if not decision.allowed and not (approved_once and decision.decision == AuthorizationDecision.ASK):
                raise Rejected("not_authorized", message="读取权限已撤销，丢弃未交付的测量结果。", executed=False)
        checker = getattr(runtime, "_check_tool_sources", None)
        if callable(checker):
            checker(session, "measure", {"source_id": prepared.source_id, "page_id": prepared.page_id})
        _page, live_source_id, live_page_id, live_revision = _target(
            runtime, session, {"source_id": prepared.source_id, "page_id": prepared.page_id}
        )
        if str(live_source_id) != prepared.source_id or str(live_page_id) != prepared.page_id:
            raise Rejected("stale_target", message="目标页面已变化，测量结果已作废。", executed=False)
        _check_revision(prepared.revision, live_revision)
        live_gen = _live_data_generation(runtime, live_page_id)
        if prepared.data_generation and str(live_gen) != prepared.data_generation:
            raise Rejected("stale_target", reason="data_generation_changed",
                           message="底层数据或定标/帧状态已变化，测量结果已作废。", executed=False)

    actual_caller = str(caller_id) if caller_id else _caller_id(runtime)
    session_id_val = _session_id(session)
    result_id = "res-" + uuid.uuid4().hex[:12]
    measured = computed["measured"]
    runtime._measure_results[result_id] = {
        "result_id": result_id,
        "caller_id": actual_caller,
        "session_id": session_id_val,
        "operation": computed["operation"],
        "source_id": prepared.source_id,
        "page_id": prepared.page_id,
        "revision": prepared.revision,
        "data_generation": prepared.data_generation,
        "title": prepared.page_title,
        "curve": computed["curve"],
        "map": computed["map"],
        "measured": measured,
        "evidence": computed["evidence"],
        "axis_info": computed["axis_info"],
        "units": computed["units"],
        "_internal": computed["_internal"],
    }
    if "scan_curves" in computed:
        runtime._measure_results[result_id]["scan_curves"] = computed["scan_curves"]
    receipt: Dict[str, Any] = {
        "ok": True,
        "result_id": result_id,
        "source_id": prepared.source_id,
        "page_id": prepared.page_id,
        "revision": prepared.revision,
        "operation": computed["operation"],
        "measured": measured,
        "evidence": computed["evidence"],
        "committable_artifacts": _committable_artifacts(computed),
        "lineage_hint": "此测量未创建可见选区。单页派生用 create_result 时沿用 source_id，parent_page_id 填本回执 page_id。",
    }
    if computed["operation"] in ("scan", "profile") and computed.get("curve"):
        receipt["lineage_hint"] += (
            "同页实测多线合图用 builtin:generic_curves，params.curves.series 每项只给 result_id 与 label，"
            "由宿主核对引用和取数，勿抄录坐标。单线可用 commit_result 登记。")
    elif "scan_curve" in receipt["committable_artifacts"]:
        count = len(computed["scan_curves"]["series"])
        receipt["lineage_hint"] = (
            f"本次测量包含 {count} 条曲线。先核对是否覆盖用户要放在同一图上的全部区域。"
            "若缺区域，先在一次 measure 的 regions 中列全并取得整组结果。"
            "仅对完整一组的 result_id 执行一次 commit_result，artifact 选 scan_curve，填写 criterion，"
            "即可在同一页绘制本次测量的曲线并保留单位、断点和来源。"
            "勿逐条提交或用 create_result 重组。引用失效后按原条件重测。")
    elif receipt["committable_artifacts"]:
        receipt["lineage_hint"] += "直接登记请优先用 commit_result，引用过期须重测。"
    if computed["operation"] == "scan_peaks":
        target = (computed.get("evidence") or {}).get("target", {})
        if target.get("scan_type") != "time" or target.get("scan_unit") not in ("fs", "ps"):
            receipt["comparison_hint"] = "没有可核对的 fs 或 ps 延迟轴。仅逐帧报告，不能纳入泵浦时间对齐或基准比较。"
        elif measured.get("peak_unit") == "index":
            receipt["comparison_hint"] = "仅有峰位索引，不能比较物理能量的大小或方向。"
        else:
            receipt["comparison_hint"] = "只在双方都有有效测量的相同时间点比较，先核对单位。不能用帧号代替时间对齐。"
    if computed["operation"] == "scan_peaks" and measured.get("drift"):
        drift = measured["drift"]
        names = list(drift["baseline"])
        if len(names) * len(drift["rows"]) <= 32:
            receipt["drift_table"] = {
                "title": prepared.page_title, "time_unit": drift["time_unit"], "unit": measured["peak_unit"],
                "baseline": drift["baseline"], "baseline_unique_times": drift["baseline_count"],
                "reporting": ("按样品逐行列出统一单位的时间、漂移 change 和有效帧数。"
                              "只有时间点、有效性与数值逐点相同才可共用整列。"
                              "同一延迟的重复帧不等于独立重复实验。"
                              "表后仅补充不可比的直接原因，不重复数列，不推断噪声、显著性或标定错误。"),
                "columns": ["region", "time", "peak", "change", "valid", "sampled"],
                "rows": [[name, point["coordinate"], point["peaks"][name], point["changes"][name],
                          point["valid_frames"][name], len(point["frame_indices"])]
                         for name in names for point in drift["rows"]],
            }
    for key in ("total", "mean", "count", "minimum", "maximum", "peak", "half_max", "axis", "peaks", "shape",
                "border", "frame_count"):
        if key in measured:
            receipt[key] = measured[key]
    return receipt


def unregister_measurement(runtime: Any, result_id: str) -> None:
    """Undo a measurement registration if final settlement fails."""
    store = getattr(runtime, "_measure_results", None)
    if isinstance(store, dict) and result_id:
        store.pop(result_id, None)


def raw_scan_snapshot(runtime: Any, page_id: str) -> Any:
    """An unprocessed source request must never fall back to displayed data."""
    try:
        snapshot = runtime.data.capture_view_data(
            page_id=page_id, scope="source_raw", include_source_transforms=False)
    except Exception as exc:
        raise Rejected("input_unavailable", reason="source_raw_unavailable", executed=False) from exc
    if getattr(snapshot, "scope", None) != "source_raw" or getattr(snapshot, "page_id", None) != page_id:
        raise Rejected("input_unavailable", reason="source_raw_unavailable", executed=False)
    return snapshot


def _profile_maximum(frame, quality, axis, coordinates):
    """A unique maximum of the mean over valid points; no interpolation or gap filling."""
    keep = np.isfinite(frame)
    if quality is not None:
        keep &= quality
    other = tuple(i for i in range(frame.ndim) if i != axis)
    counts = keep.sum(axis=other)
    sums = np.sum(frame, axis=other, dtype=np.float64, where=keep)
    means = np.divide(sums, counts, out=np.full_like(sums, np.nan), where=counts > 0)
    finite = means[np.isfinite(means)]
    if not finite.size:
        return None, "missing", 0
    if finite.size < 2:
        return None, "insufficient", 0
    if finite.max() == finite.min():
        return None, "flat", 0
    maxima = np.flatnonzero(means == finite.max())
    if maxima.size > 1:
        return None, "tied", 0
    pos = int(maxima[0])
    return float(coordinates[pos]), "ok", int(counts[pos])


def _peak_drift(rows, names, conditions, scan_type, scan_unit):
    """Average repeated effective delays before estimating a per-region reference."""
    scales = {"fs": 1, "ps": 1000}
    if scan_type != "time" or scan_unit not in scales:
        raise Rejected("input_unavailable", reason="unknown_time_axis", executed=False,
                       message="当前扫描轴没有可核对的延迟单位或时间定标，不能计算相对时间基准。",
                       next_action="请确认延迟轴和零点。可先去掉 drift 只读逐帧峰位。")
    output_unit = conditions.get("time_unit", scan_unit)
    factor = scales[scan_unit] / scales[output_unit]
    by_time = {}
    for row in rows:
        coordinate = row["coordinate"] * factor
        by_time.setdefault(coordinate, []).append(row)
    aligned = []
    for coordinate, frames in sorted(by_time.items()):
        item = {"coordinate": coordinate, "frame_indices": [f["frame_index"] for f in frames],
                "peaks": {}, "valid_frames": {}, "changes": {}}
        for name in names:
            peaks = [f["peaks"][name] for f in frames if f["peaks"][name] is not None]
            item["valid_frames"][name] = len(peaks)
            item["peaks"][name] = float(np.mean(peaks)) if peaks else None
        aligned.append(item)
    baselines, counts = {}, {}
    estimator = np.median if conditions["statistic"] == "median" else np.mean
    for name in names:
        reference = [r["peaks"][name] for r in aligned
                     if r["coordinate"] < conditions["baseline_before"] and r["peaks"][name] is not None]
        counts[name] = len(reference)
        baseline = baselines[name] = float(estimator(reference)) if reference else None
        for row in aligned:
            value = row["peaks"][name]
            row["changes"][name] = value - baseline if value is not None and baseline is not None else None
    if not any(counts.values()):
        raise Rejected("input_unavailable", reason="no_valid_baseline", executed=False,
                       message="所选基准之前没有有效峰位，无法计算漂移。",
                       next_action="核实时间起点及基准范围，或去掉 drift 只读逐帧峰位。")
    return {"time_unit": output_unit, "rows": aligned, "baseline": baselines,
            "baseline_count": counts, "missing_baseline": [n for n in names if not counts[n]]}


def _scan_quantile(view, data, quality, axes, meta, times, args, cancel_token):
    """Quantiles of positive net spectral mass, with one full XY integration per energy."""
    first, last = args.get("frame_range", (0, len(times)-1))
    if first < 0 or first > last or last >= len(times):
        raise invalid("frame_range", f"首尾原始帧索引须按升序落在 0 到 {len(times)-1} 之间")
    quantile = float(args["quantile"])
    regions = args["regions"]
    names = [region["id"] for region in regions]
    if not names or len(names) != len(set(names)):
        raise invalid("regions", "至少一个区域，区域 id 须唯一")
    units = args.get("units", "index")
    if not meta["E"]["physical_selectable"]:
        raise Rejected("input_unavailable", reason="uncalibrated_energy", executed=False,
                       message="能量轴缺少物理坐标或单位，不能确定升序能量分位数。")
    rows = [{"frame_index": i, "coordinate": float(times[i]), "quantiles": {}, "status": {}, "net_counts": {}}
            for i in range(first, last+1)]
    selected = {}

    def indices(axis, *windows):
        values = axes[axis]
        mask = np.ones(len(values), dtype=bool)
        for ranges in windows:
            if axis in ranges:
                if units == "physical":
                    _check_physical_selectable(axis, meta, "regions")
                mask &= _range_keep(values, ranges[axis], units)
        result = np.flatnonzero(mask)
        if not result.size:
            raise Rejected("input_unavailable", reason="empty_range", axis=axis)
        return result

    for region in regions:
        _check_cancel(cancel_token)
        name = region["id"]
        x, y = (indices(axis, region["ranges"]) for axis in ("X", "Y"))
        bx, by = (indices(axis, region["background"]) for axis in ("X", "Y"))
        overlap_x, overlap_y = np.intersect1d(x, bx), np.intersect1d(y, by)
        overlap = int(overlap_x.size * overlap_y.size)
        if overlap or x.size * y.size != bx.size * by.size:
            def sampled(xx, yy):
                return {"points": int(xx.size * yy.size),
                        "X": [int(xx[0]), int(xx[-1])], "Y": [int(yy[0]), int(yy[-1])]}

            raise Rejected(
                "invalid_arguments", field="background", reason="invalid_value", executed=False,
                expected="信号区域和背景不能重叠" if overlap else "背景与信号在原网格上必须包含相同数量的动量点",
                region_id=name, signal_indices=sampled(x, y), background_indices=sampled(bx, by),
                overlap_points=overlap,
                next_action="返回的 X、Y 是实际采样的首末索引，从 0 开始，含两端。"
                            "紧邻的背景框从信号边界外第一个采样点开始，不能共用边界采样点。"
                            "保留原信号框，按原轴坐标、单位和用户确认的方向核对等采样面积的背景。")
        energy = indices("E", args.get("ranges", {}), region["ranges"])
        energy = energy[np.argsort(axes["E"][energy], kind="stable")]
        coordinates = axes["E"][energy]
        selected[name] = dict(signal_points=len(x)*len(y), background_points=len(bx)*len(by),
                              energy_count=len(energy), energy_range=[float(coordinates[0]), float(coordinates[-1])])
        signal_grid, background_grid = np.ix_(x, y, energy), np.ix_(bx, by, energy)
        for row in rows:
            _check_cancel(cancel_token)
            i = row["frame_index"]
            frame = data[..., i]
            signal = frame[signal_grid]
            background = frame[background_grid]
            value, total, status = None, None, "missing"
            if (np.isfinite(signal).all() and np.isfinite(background).all()
                    and (quality is None or (quality[..., i][signal_grid].all()
                                             and quality[..., i][background_grid].all()))):
                mass = signal.sum(axis=(0, 1), dtype=np.float64) - background.sum(axis=(0, 1), dtype=np.float64)
                cumulative = np.cumsum(np.maximum(mass, 0.))
                total = float(cumulative[-1])
                status = "zero_total"
                if total > 0:
                    pos = int(np.searchsorted(cumulative, quantile*total, side="left" if quantile else "right"))
                    value = float(coordinates[pos])
                    status = "ok"
            row["quantiles"][name] = value
            row["net_counts"][name] = total
            row["status"][name] = status
    scan = view.snapshot.scan
    kind = str(scan.scan_type or "scan")
    scan_unit = str(scan.unit or ("fs" if kind == "time" else ""))
    quantity = ("累计净强度的中位能量 E50" if quantile == 0.5
                else f"累计净强度的分位能量 (q={quantile:g})")
    measured = dict(operation="scan_quantile", axis="E", quantile=quantile, rows=rows, frame_count=len(rows),
                    scan_unit=scan_unit, energy_unit=meta["E"]["unit"], quantity_name=quantity,
                    definition=("按能量升序，首个净强度为正的采样点" if quantile == 0 else
                                "按能量升序，归一化累计净强度首次达到指定比例的采样点能量"))
    evidence = {
        "target": dict(source_id=view.source_id, page_id=view.page_id, revision=view.revision,
                       data_generation=int(view.data_generation), scope="source_raw", include_source_transforms=False,
                       scan_type=kind, scan_unit=scan_unit),
        "conditions": dict(operation="scan_quantile", regions=regions, units=units, ranges=args.get("ranges", {}),
                           frame_range=[first, last], quantile=quantile, direction="ascending_energy",
                           background="equal_area_sum", negative="clip_zero", incomplete="null"),
        "axes": _build_axes_evidence(meta, SPATIAL_KEYS, retained_axes=["E"]),
        "selection": selected,
    }
    positions = [r["coordinate"] for r in rows]
    series = [dict(label=name, x_data=positions, y_data=[row["quantiles"][name] for row in rows]) for name in names]
    lines = dict(xlabel=str(scan.label or kind), x_unit=scan_unit, ylabel=f"Energy quantile ({quantile:g})",
                 y_unit=meta["E"]["unit"], series=series)
    curve = None
    if len(series) == 1:
        curve = dict(x=positions, y=series[0]["y_data"], xlabel=lines["xlabel"],
                     x_axis_key="delay" if kind == "time" else kind, x_unit=scan_unit)
    return {"operation": "scan_quantile", "measured": measured, "evidence": evidence,
            "curve": curve, "map": None, "units": units, "scan_curves": lines,
            "axis_info": meta, "_internal": {"is_scan": True}}


def _scan_peaks(view, data, quality, axes, meta, times, args, cancel_token):
    axis = args.get("axis", "E")
    dim = SPATIAL_KEYS.index(axis)
    units = args.get("units", "index")
    regions = args.get("regions", [])
    names = [item["id"] for item in regions]
    if not names or len(set(names)) != len(names):
        raise invalid("regions", "至少一个区域，区域 id 须唯一")
    diff = args.get("difference")
    drift = args.get("drift")
    native = meta[axis]["unit"] or "index"
    peak_unit, factor = native, 1.0
    if diff:
        left, right = diff["left"], diff["right"]
        if left == right or left not in names or right not in names:
            raise invalid("difference", "left 和 right 必须是两个不同的区域 id")
    if diff or drift:
        peak_unit = (diff or drift).get("unit", native)
        if peak_unit != native and not (drift and peak_unit == "index"):
            scales = {"eV": 1.0, "meV": 1e-3}
            if native not in scales or peak_unit not in scales:
                raise invalid("difference.unit" if diff else "drift.unit", "仅支持原单位或 eV 与 meV 互换，索引轴请省略 unit")
            factor = scales[native] / scales[peak_unit]

    scan = view.snapshot.scan
    kind = str(scan.scan_type or "scan")
    scan_unit = str(scan.unit or ("fs" if kind == "time" else ""))
    rows = [{"frame_index": i, "coordinate": float(t), "peaks": {}, "peak_indices": {}, "status": {},
             "peak_counts": {}, "difference": None, "change": None} for i, t in enumerate(times)]
    selections = {}
    for item in regions:
        name = item["id"]
        indices = []
        bounds = {}
        for role in SPATIAL_KEYS:
            coords = axes[role]
            mask = np.ones(coords.size, dtype=bool)
            for ranges in (args.get("ranges", {}), item["ranges"]):
                if role in ranges:
                    if units == "physical":
                        _check_physical_selectable(role, meta, "ranges")
                    mask &= _range_keep(coords, ranges[role], units)
            selected = np.flatnonzero(mask)
            if not selected.size:
                raise Rejected("input_unavailable", reason="empty_range", region=name, axis=role)
            bounds[role] = {"index_range": [int(selected[0]), int(selected[-1])],
                            "count": int(selected.size),
                            "coordinates": [float(coords[selected[0]]), float(coords[selected[-1]])]}
            indices.append(selected)
        selections[name] = bounds
        grid = np.ix_(*indices)
        for i, row in enumerate(rows):
            _check_cancel(cancel_token)
            block = data[..., i][grid]
            valid = quality[..., i][grid] if quality is not None else None
            position, status, count = _profile_maximum(block, valid, dim, indices[dim])
            index = int(position) if position is not None else None
            row["peak_indices"][name] = index
            row["peaks"][name] = (None if index is None else float(index) if peak_unit == "index"
                                  else float(axes[axis][index])*factor)
            row["status"][name] = status
            row["peak_counts"][name] = count

    baseline = None
    if diff:
        for row in rows:
            a, b = row["peaks"][left], row["peaks"][right]
            if a is not None and b is not None:
                row["difference"] = a - b
        before = diff.get("baseline_before")
        if before is not None:
            reference = [row["difference"] for row in rows
                         if row["coordinate"] < before and row["difference"] is not None]
            if not reference:
                raise Rejected("input_unavailable", reason="no_valid_baseline", executed=False)
            baseline = float(np.mean(reference))
        for row in rows:
            if row["difference"] is not None:
                row["change"] = row["difference"] - (baseline or 0.)
    measured = {"operation": "scan_peaks", "axis": axis, "scan_unit": scan_unit, "peak_unit": peak_unit,
                "baseline": baseline, "rows": rows, "frame_count": len(rows)}
    evidence = {
        "target": {"source_id": view.source_id, "page_id": view.page_id, "revision": view.revision,
                   "data_generation": int(view.data_generation), "scope": "source_raw", "include_source_transforms": False,
                   "scan_type": kind, "scan_unit": scan_unit},
        "conditions": {"operation": "scan_peaks", "axis": axis, "units": units, "ranges": args.get("ranges", {}),
                       "regions": regions, "difference": diff, "aggregation": "mean_valid",
                       "peak_rule": "unique_maximum_nonflat", "missing": "null"},
        "axes": _build_axes_evidence(meta, SPATIAL_KEYS, retained_axes=[axis]),
        "selection": selections,
    }
    series = ([{"label": f"{left} − {right}", "y_data": [row["change"] for row in rows]}] if diff else
              [{"label": name, "y_data": [row["peaks"][name] for row in rows]} for name in names])
    positions = times.tolist()
    x_unit = scan_unit
    if drift:
        normalized = _peak_drift(rows, names, drift, kind, scan_unit)
        measured["drift"] = normalized
        evidence["conditions"]["drift"] = {**drift, "duplicates": "mean_valid", "interpolation": "none"}
        x_unit = normalized["time_unit"]
        positions = [entry["coordinate"] for entry in normalized["rows"]]
        series = [{"label": name, "y_data": [entry["changes"][name] for entry in normalized["rows"]]}
                  for name in names]
    for item in series:
        item["x_data"] = positions
    lines = {"xlabel": str(scan.label or kind), "x_unit": x_unit,
             "ylabel": "Peak shift" if drift or baseline is not None else "Peak difference" if diff else "Peak position",
             "y_unit": peak_unit, "series": series}
    curve = None
    if len(series) == 1:
        curve = {"x": positions, "y": series[0]["y_data"], "xlabel": lines["xlabel"],
                 "x_axis_key": "delay" if kind == "time" else kind, "x_unit": x_unit}
    return {"operation": "scan_peaks", "measured": measured, "evidence": evidence,
            "curve": curve, "map": None, "units": units, "scan_curves": lines,
            "axis_info": meta, "_internal": {"is_scan": True}}


def prepare_deferred_measurement(runtime: Any, session: Any, args: Mapping[str, Any], *,
                                 captured=None) -> DeferredMeasurement:
    """Resolve image references and capture immutable inputs on the UI thread."""
    args = deepcopy(dict(args))
    page, source_id, page_id, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    if captured is not None:
        _validate_snapshot(page, captured)
    operation = str(args.get("operation") or "")
    if operation not in ("stats", "profile", "peaks", "map", "scan", "scan_peaks", "scan_quantile"):
        raise invalid("operation", "stats / profile / peaks / map / scan / scan_peaks / scan_quantile")
    session_id = _session_id(session)
    revocation = getattr(runtime, "_source_revocations", {}).get((session_id, source_id), 0)
    auth_generation = getattr(runtime, "auth_generation", 0)
    pointing_info: Optional[Dict[str, Any]] = None
    if args.get("image_id"):
        if args.get("boxes") or args.get("units", "index") != "index":
            raise invalid("image_id", "图上标记不能与物理坐标或 boxes 混用")
        snapshot_ptr = captured if captured is not None else _snapshot(runtime, page_id)
        ptr_gen = _snapshot_data_generation(snapshot_ptr)
        reference = _plot_reference(runtime, str(args["image_id"]), page_id, revision,
                                    session=session, data_generation=ptr_gen)
        panels_list = list(reference.get("panels") or ())
        if not panels_list:
            raise Rejected("unsupported_page_kind", message="该图不支持图上定位测量。")
        number = int(args.get("panel") or (1 if len(panels_list) == 1 else 0))
        if not 1 <= number <= len(panels_list):
            raise invalid("panel", f"指定原图面板编号 1–{len(panels_list)}")
        panel = panels_list[number - 1]
        if len(args.get("region") or ()) not in (2, 4):
            raise invalid("region", "[u,v] 或 [左,上,右,下]")
        snapshot_replayed, _ordered_ptr, _meta_ptr, _rotation_ptr = _replay_page_view(snapshot_ptr, page)
        coords = snapshot_coords(snapshot_replayed)
        selected = panel.locate(coords, args["region"])
        pointing_normal = SPATIAL_KEYS[panel.normal]
        pointing_layer = int(panel.layers[0]) if panel.layers[0] == panel.layers[1] else None
        pointing_info = {
            "image_id": str(args["image_id"]),
            "panel": number,
            "region": [float(v) for v in args["region"]],
            "axes": [str(panel.axes[0]), str(panel.axes[1])],
            "indices": [[int(selected[0][0]), int(selected[0][1])], [int(selected[1][0]), int(selected[1][1])]],
            "normal": pointing_normal,
            "layer": pointing_layer,
            "layers": [int(panel.layers[0]), int(panel.layers[1])],
            "flipped": bool(panel.flip),
        }
        # 图上定位以面板两轴索引范围为准，限制在当前面板窗口内。
        ranges = dict(args.get("ranges") or {})
        ranges[panel.axes[0]] = [selected[0][0], selected[0][1]]
        ranges[panel.axes[1]] = [selected[1][0], selected[1][1]]
        args = dict(args, ranges=ranges, units="index")
        args.pop("boxes", None)

    if operation in ("scan", "scan_peaks", "scan_quantile"):
        raw_snapshot = None
        if operation in ("scan_peaks", "scan_quantile"):
            raw_snapshot = captured if captured is not None else raw_scan_snapshot(runtime, page_id)
            if (not source_id or raw_snapshot.source_id != source_id or raw_snapshot.page_id != page_id
                    or raw_snapshot.scope != "source_raw"):
                raise Rejected("stale_target", reason="raw_source_mismatch", executed=False)
        elif runtime.data is not None:
            try:
                raw_snapshot = runtime.data.capture_view_data(page_id=page_id, scope="source_raw")
            except Exception:
                raw_snapshot = None
        snapshot = raw_snapshot if raw_snapshot is not None else _snapshot(runtime, page_id)
        _validate_snapshot(page, snapshot)
        params = _page_params(page)
        view = _PreparedScan(source_id, page_id, str(getattr(page, "title", "") or ""), revision,
                             str(_snapshot_data_generation(snapshot)), snapshot,
                             _authoritative_rotation(snapshot, params), tuple(_parse_crop_regions(params)),
                             pointing_info)
    else:
        view = prepare_numeric_view(runtime, session, dict(args, page_id=page_id, revision=revision),
                                    captured=captured, pointing_info=pointing_info)
    return DeferredMeasurement(view, args, session_id, _caller_id(runtime), revocation, auth_generation)


def compute_deferred_measurement(prepared: DeferredMeasurement, *, cancel_token=None) -> Dict[str, Any]:
    """Pure worker. A discarded job never creates a usable result reference."""
    _check_cancel(cancel_token)
    view, args = prepared.view, prepared.args
    if isinstance(view, _PreparedScan):
        source_id, page_id, revision = view.source_id, view.page_id, view.revision
        snapshot, pointing_info = view.snapshot, view.pointing_info
        operation = args["operation"]
        scan_values = None
        snap_scope_val = str(getattr(getattr(snapshot, "scope", ""), "value", getattr(snapshot, "scope", "")) or "")
        snap_gen = _snapshot_data_generation(snapshot)
        scan = getattr(snapshot, "scan", None)
        if scan is not None:
            scan_values = np.asarray(getattr(scan, "values", np.asarray([])), dtype=np.float64).reshape(-1)
        raw_array, raw_mask = arrays_in_axis_order(snapshot)
        if scan_values is None or scan_values.size == 0:
            raise Rejected("no_scan", message="当前页面没有可用的扫描轴。")
        if raw_array.ndim != 4:
            raise Rejected("no_scan", message="扫描积分需要完整 4D 帧序列，不能从已求和的 3D 数据反推。")
        if (scan_values.size != raw_array.shape[3] or not np.isfinite(scan_values).all()
                or getattr(scan, "frame_count", scan_values.size) != scan_values.size):
            raise Rejected("input_unavailable", reason="scan_length_mismatch",
                           message=f"扫描轴长度 ({scan_values.size}) 与 4D 帧数 ({raw_array.shape[3]}) 不一致。")
        if operation == "scan" and args.get("axis") is not None:
            raise invalid("axis", "stats 和 scan 请省略 axis")
        if args.get("border") is not None:
            raise invalid("border", "背景对照请另用 stats 试算")
        axes = list(getattr(snapshot, "axes", ()) or ())
        by_role: Dict[str, Tuple[int, np.ndarray, Any]] = {}
        for index, axis in enumerate(axes[:3]):
            role = str(getattr(axis, "role", "") or "").strip().upper()
            if role not in SPATIAL_KEYS:
                role = SPATIAL_KEYS[index]
            values_raw = np.asarray(getattr(axis, "values", np.arange(raw_array.shape[index])), dtype=np.float64).reshape(-1)
            by_role.setdefault(role, (index, values_raw, axis))
        roles = []
        dims = []
        vals: Dict[str, np.ndarray] = {}
        scan_meta: Dict[str, Any] = {}
        for role in SPATIAL_KEYS:
            if role not in by_role:
                raise Rejected("input_unavailable", reason="missing_axis", message="扫描数据缺少空间轴。")
            dim, values_raw, axis_obj = by_role[role]
            dims.append(dim)
            roles.append(role)
            expected_len = int(raw_array.shape[dim])
            eff_vals, axis_meta = _build_axis_meta(axis_obj, role, values_raw, expected_len)
            vals[role] = eff_vals
            scan_meta[role] = axis_meta
        if sorted(dims) == [0, 1, 2] and dims != [0, 1, 2]:
            raw_array = np.transpose(raw_array, dims + [3])
            if raw_mask is not None:
                raw_mask = np.transpose(raw_mask, dims + [3])
        if operation == "scan_peaks":
            return _scan_peaks(view, raw_array, raw_mask, vals, scan_meta, scan_values, args, cancel_token)
        if operation == "scan_quantile":
            return _scan_quantile(view, raw_array, raw_mask, vals, scan_meta, scan_values, args, cancel_token)
        scan_rotation = view.rotation_deg
        scan_boxes = view.boxes
        applied = getattr(snapshot, "metadata", {}) or {}
        crop_mask = None
        if abs(scan_rotation) >= 1e-6 or scan_boxes:
            spatial_shape = tuple(int(size) for size in raw_array.shape[:3])
            if abs(scan_rotation) >= 1e-6 and not applied.get("rotation_applied"):
                try:
                    border_mask = np.asarray(xy_canvas_mask(spatial_shape[:2], scan_rotation), dtype=bool)
                    frames = []
                    for frame_index in range(raw_array.shape[3]):
                        _check_cancel(cancel_token)
                        frame = raw_array[..., frame_index]
                        finite = np.isfinite(frame)
                        if raw_mask is not None:
                            finite &= raw_mask[..., frame_index]
                        filled = np.where(finite, frame, 0.0).astype(np.float32)
                        rotated = _ndimage_rotate(filled, scan_rotation, axes=(0, 1), reshape=False,
                                                  order=1, mode="constant", cval=0.0).astype(np.float64)
                        fmask = np.broadcast_to(border_mask[..., None], frame.shape).copy()
                        if not bool(finite.all()):
                            rotated_finite = _ndimage_rotate(
                                finite.astype(np.float32), scan_rotation, axes=(0, 1),
                                reshape=False, order=0, mode="constant", cval=0.0,
                            )
                            fmask &= rotated_finite > 0.5
                        frames.append(np.where(fmask, rotated, np.nan))
                    raw_array = np.stack(frames, axis=3)
                    raw_mask = None  # Invalid inputs were excluded before rotation and restored as NaN.
                except JobCancelled:
                    raise
                except Exception as exc:
                    raise Rejected("input_unavailable", reason="rotation_replay_failed",
                                   message="扫描旋转条件无法重放：" + str(exc)[:160])
            if scan_boxes and not applied.get("crop_applied"):
                coords3 = {role: np.asarray(vals[role], dtype=np.float64) for role in roles}
                # Replay geometric operations independently of any frame's missing values.
                # Erasure and rotated selections leave holes inside the bounding box.
                context = {
                    "view": "3d", "data": np.ones(spatial_shape, dtype=np.float32), "coords": coords3,
                    "full_shape": spatial_shape, "rotation_angle": scan_rotation,
                }
                try:
                    result_ctx = apply_crop_regions(context, scan_boxes, rotation_angle=scan_rotation)
                    if result_ctx.get("crop_empty") or result_ctx.get("view") != "3d":
                        raise Rejected("empty_source", message="页面裁剪后没有可做逐帧积分的三维数据。")
                    crop_mask = np.isfinite(_crop_valid_values(result_ctx))
                    bounds = result_ctx.get("data_bounds")
                    if isinstance(bounds, (list, tuple)) and len(bounds) == 6:
                        slices = tuple(slice(int(bounds[2 * i]), int(bounds[2 * i + 1]) + 1)
                                       for i in range(3)) + (slice(None),)
                        raw_array = raw_array[slices]
                        if raw_mask is not None:
                            raw_mask = raw_mask[slices]
                        vals = {
                            role: np.asarray(coords3[role][bounds[2 * i]:bounds[2 * i + 1] + 1],
                                             dtype=np.float64)
                            for i, role in enumerate(roles)
                        }
                        for role in roles:
                            scan_meta[role]["length"] = int(vals[role].size)
                except Rejected:
                    raise
                except Exception as exc:
                    raise Rejected("input_unavailable", reason="crop_replay_failed",
                                   message="页面选区裁剪无法重放：" + str(exc)[:160])
        # 构造仅空间的三维选取掩膜（不依赖数据值）。
        spatial_mask = _selection_mask(raw_array[..., 0], roles, vals, args, meta=scan_meta)
        if crop_mask is not None:
            spatial_mask &= crop_mask
        if not np.any(spatial_mask):
            raise Rejected("input_unavailable", reason="empty_range")
        # Apply the same spatial domain to each frame, with independent quality and finite masks.
        y_values = np.full(scan_values.size, np.nan)
        valid = np.zeros_like(spatial_mask)
        selected_voxels = valid_voxels = 0
        frame_counts = []
        for index in range(scan_values.size):
            _check_cancel(cancel_token)
            frame = raw_array[..., index]
            selected = spatial_mask if raw_mask is None else spatial_mask & raw_mask[..., index]
            selected_voxels += int(np.count_nonzero(selected))
            keep = selected & np.isfinite(frame)
            count = int(np.count_nonzero(keep))
            frame_counts.append(count)
            if count:
                valid |= keep
                valid_voxels += count
                y_values[index] = np.sum(frame, where=keep, dtype=np.float64)
        valid_frame_count = int(np.count_nonzero(np.isfinite(y_values)))
        if valid_frame_count == 0:
            raise Rejected("input_unavailable", reason="empty_range",
                           message="所选空间范围在所有扫描帧上均无有效有限值。")
        missing_frame_count = int(scan_values.size - valid_frame_count)
        scan_type = str(getattr(scan, "scan_type", "") or "").strip().lower()
        xlabel = str(getattr(scan, "label", "") or "Scan")
        unit = str(getattr(scan, "unit", "") or "").strip()
        if scan_type == "time" and not unit:
            unit = "fs"
        x_axis_key = "delay" if scan_type == "time" else (scan_type or "scan")
        ordered_scan = [(role, vals[role]) for role in roles]
        sel_evidence, warnings = _selection_evidence(spatial_mask, roles, vals, scan_meta, args)
        if missing_frame_count > 0:
            warnings.append(f"有 {missing_frame_count} 个扫描帧在所选范围内无有效样本，已保留位置并记为缺测（非零）。")
        for role in roles:
            if scan_meta[role].get("source") == "length_mismatch":
                warnings.append(f"轴 {role} 坐标长度与数组不符，已退回索引，不可用于物理范围选择。")
        visual_status, visual_info = _verify_visual_alignment(
            pointing_info, sel_evidence["actual_index_ranges"], roles, valid
        )
        if visual_status == "mismatch":
            warnings.append("图上定位区域或法向层与实际扫描取样范围不一致。")
        scan_evidence = {
            "target": {
                "source_id": source_id,
                "page_id": page_id,
                "revision": revision,
                "data_generation": snap_gen,
                "scope": snap_scope_val or "source_raw",
                "kind": "4d",
                "frame_index": None,
                "time_interval": None,
                "frame_count": int(scan_values.size),
                "scan_type": scan_type or "scan",
                "scan_unit": unit,
                "rotation_deg": float(scan_rotation),
                "e_flipped": bool(getattr(snapshot, "e_flipped", False)),
                "cropped": bool(scan_boxes),
            },
            "axes": _build_axes_evidence(scan_meta, roles, integrated_axes=roles),
            "selection": sel_evidence,
            "samples": {
                "count_kind": "scan_frames",
                "frame_count": int(scan_values.size),
                "valid_frames": valid_frame_count,
                "missing_frames": missing_frame_count,
                "voxel_per_frame": int(np.count_nonzero(spatial_mask)),
                "selected_count": selected_voxels,
                "valid_count": valid_voxels,
                "excluded_count": int(selected_voxels - valid_voxels),
            },
            "visual": visual_info,
            "warnings": warnings,
        }
        curve = {
            "x": scan_values.tolist(),
            "y": [float(v) if np.isfinite(v) else None for v in y_values.tolist()],
            "xlabel": xlabel,
            "x_unit": unit,
            "x_axis_key": x_axis_key,
            "scan_type": scan_type or "scan",
        }
        measured = {
            "operation": "scan",
            "units": str(args.get("units") or "index"),
            "boxes": [list(box) for box in (args.get("boxes") or ())],
            "ranges": {str(k): list(v) for k, v in (args.get("ranges") or {}).items()},
            "frame_count": int(scan_values.size),
            "point_count": int(y_values.size),
            "valid_frames": valid_frame_count,
            "missing_frames": missing_frame_count,
            "scan_type": scan_type or "scan",
            "scan_unit": unit,
            "total": float(np.nansum(y_values)) if np.isfinite(y_values).any() else None,
            "trace": {"x_min": float(scan_values.min()), "x_max": float(scan_values.max())},
            "checks": [{"total": float(value) if np.isfinite(value) else None,
                        "coordinate": float(coordinate), "valid_count": count}
                       for value, coordinate, count in zip(y_values, scan_values, frame_counts)],
        }
        return {
            "operation": "scan",
            "units": measured["units"],
            "curve": curve,
            "map": None,
            "measured": measured,
            "evidence": scan_evidence,
            "axis_info": scan_meta,
            "_internal": {
                "roles": list(roles),
                "grid_shape": tuple(int(s) for s in spatial_mask.shape),
                "coords_digest": _coords_digest(ordered_scan),
                "rotation_deg": float(scan_rotation),
                "e_flipped": bool(getattr(snapshot, "e_flipped", False)),
                "frame_index": None,
                "frame_count": int(scan_values.size),
                "time_interval": None,
                "is_scan": True,
                "mask": spatial_mask.copy(),
                "pointing": pointing_info,
                "visual_status": visual_status,
                "data_generation": snap_gen,
            },
        }
    return compute_numeric_measurement(view, args, cancel_token=cancel_token)


def register_deferred_measurement(runtime: Any, session: Any, prepared: DeferredMeasurement,
                                  computed: Mapping[str, Any], *, approved_once: bool = False) -> Dict[str, Any]:
    """Revalidate on delivery, including a revoke followed by an immediate re-grant."""
    key = (prepared.session_id, prepared.view.source_id)
    if (_session_id(session) != prepared.session_id or _caller_id(runtime) != prepared.caller_id
            or getattr(runtime, "_source_revocations", {}).get(key, 0) != prepared.source_revocation
            or getattr(runtime, "auth_generation", 0) != prepared.auth_generation):
        raise Rejected("not_authorized", reason="measurement_scope_changed", executed=False,
                       next_action="测量期间授权或会话已变化，请核对当前页面权限后重新 measure。")
    return register_numeric_measurement(runtime, session, prepared.view, computed,
                                        caller_id=prepared.caller_id, approved_once=approved_once)


def measure(runtime: Any, session: Any, args: Mapping[str, Any], *, captured=None) -> Dict[str, Any]:
    prepared = prepare_deferred_measurement(runtime, session, args, captured=captured)
    call = tool_dispatch.current_call_context()
    token = call.cancel_token if call else None
    computed = compute_deferred_measurement(prepared, cancel_token=token)
    _check_cancel(token)
    # Synchronous dispatch reaches this handler only after runtime authorization.
    return register_deferred_measurement(runtime, session, prepared, computed, approved_once=call is not None)


# --------------------------------------------------------------------------- preview / commit_result


def _render_result_png(result: Mapping[str, Any]) -> Tuple[bytes, Dict[str, Any]]:
    curve = result.get("curve")
    map_spec = result.get("map")
    scan = result.get("scan_curves")
    figure = Figure(figsize=(7.2, 4.6), layout="constrained")
    if isinstance(scan, Mapping) and scan.get("series"):
        ax = figure.subplots()
        for item in scan["series"]:
            x = np.asarray(item["x_data"], dtype=np.float64)
            y = np.asarray(item["y_data"], dtype=np.float64)
            ax.plot(x, y, marker="o", markersize=3)
        for key, setter in (("x", ax.set_xlabel), ("y", ax.set_ylabel)):
            label = str(scan.get(key + "label") or key.upper())
            unit = str(scan.get(key + "_unit") or "")
            if unit and f"({unit})" not in label:
                label += f" ({unit})"
            setter(label, parse_math=False)
        labels = [str(item["label"]) for item in scan["series"]]
        legend = ax.legend(ax.lines, labels, loc="center left", bbox_to_anchor=(1, .5),
                           frameon=False, fontsize="small")
        for text in legend.get_texts():
            text.set_parse_math(False)
        metadata = {"curve_count": len(labels), "labels": labels}
    elif isinstance(curve, Mapping) and curve.get("x") is not None:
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
    return render_figure_png(figure), metadata


def _committable_artifacts(result: Mapping[str, Any]) -> List[str]:
    operation = result.get("operation")
    if operation in ("scan_peaks", "scan_quantile") and result.get("scan_curves"):
        return ["scan_curve"]
    if operation in ("scan", "profile") and result.get("curve"):
        return ["slice_dos"]
    if operation == "map":
        axes = frozenset((result.get("map") or {}).get("axes") or ())
        return [kind for kind, pair in _MAP_AXES.items() if axes == pair]
    return []


_MAP_AXES = {"slice_xy": {"X", "Y"}, "slice_xz": {"X", "E"}, "slice_yz": {"Y", "E"}}


def _owned_result(runtime: Any, session: Any, result_id: str, label: str) -> Dict[str, Any]:
    result = (getattr(runtime, "_measure_results", {}) or {}).get(result_id)
    if result is None:
        raise Rejected("not_found", field="result_id", reason="measurement_reference_missing", executed=False,
                       message=f"找不到{label}，本次未写入。",
                       next_action="核对本会话 measure 成功回执的 result_id 原值，勿使用页面、图片或请求 ID。"
                                   "曾尝试提交时先用 get_workspace 核对已登记页，确认缺失后再在同一原页重新 measure。")
    _check_ref_owner(result, runtime, session, label)
    return result


def resolve_result_target(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    """Resolve references before runtime authorization, never infer a result from focus or recency."""
    result = _owned_result(runtime, session, str(args.get("result_id") or ""), "临时测量结果")
    resolved = dict(args)
    if not str(resolved.get("page_id") or "").strip():
        resolved["page_id"] = result["page_id"]
    return resolved


def _ensure_result_access(runtime: Any, session: Any, result_id: str, page_id: str, revision: str,
                          *, current_data_generation: Optional[int] = None,
                          label: str = "临时结果") -> Dict[str, Any]:
    result = _owned_result(runtime, session, result_id, label)
    if str(result.get("page_id") or "") != page_id:
        raise Rejected("stale_target", reason="target_changed", field="page_id", executed=False,
                       next_action=f"{label}属于其他页面，请原样传入同一次 measure 回执的 page_id、revision 和 result_id。")
    if result.get("revision") != revision:
        raise Rejected("stale_target", reason="revision_changed", field="revision", executed=False,
                       next_action="页面已变化：请对同一页面调用 describe_page 获取新 revision 并重新 measure。")
    if current_data_generation is not None and result.get("data_generation") is not None:
        if int(result.get("data_generation")) != int(current_data_generation):
            raise Rejected("stale_target", reason="data_generation_changed", field="result_id", executed=False,
                           next_action="数据代次已变更：请重新调用 measure。")
    return result


def _live_data_generation(runtime: Any, page_id: str) -> int:
    # Missing or mismatched snapshots must never disable the generation check.
    return _snapshot_data_generation(_snapshot(runtime, page_id))


def bind_measured_series(runtime: Any, session: Any, args: Mapping[str, Any],
                         params: Dict[str, Any]) -> Dict[str, Any]:
    """Resolve an explicitly referenced group atomically. Never infer identity from values."""
    spec = params.get("curves")
    series = spec.get("series") if isinstance(spec, Mapping) else None
    referenced = isinstance(series, (list, tuple)) and any(
        isinstance(item, Mapping) and "result_id" in item for item in series)
    if not referenced and "measured_series" not in params:
        return params
    consumer = page_provider(runtime, args.get("page_kind"))
    if getattr(consumer, "accepts_measured_series", False) is not True:
        if referenced:
            raise invalid("page_kind", "请用 list_page_types 选择声明 accepts_measured_series 的页型",
                          reason="measurement_input_not_supported")
        return params
    if "measured_series" in params:
        raise invalid("params.measured_series", "测量来源由宿主填写，请在 curves.series 指定 result_id")
    field = "params.curves.series"
    if len(series) > 12 or any(
            not isinstance(item, Mapping) or set(item) - {"result_id", "label"}
            or not isinstance(item.get("result_id"), str) or not 0 < len(item["result_id"].strip()) <= 128
            or ("label" in item and not isinstance(item.get("label"), str))
            for item in series):
        raise invalid(field, "最多 12 条引用，每条只填 result_id 和可选 label，不混填手工坐标")
    ids = [item["result_id"] for item in series]
    if len(set(ids)) != len(ids):
        raise invalid(field, "每项使用不同的测量引用")
    parent = args.get("parent_page_id")
    if not parent:
        raise invalid("parent_page_id", "本组 measure 回执共同的 page_id")
    _, source_id, page_id, revision = _target(runtime, session, dict(args, page_id=parent))
    _check_revision(args.get("revision"), revision)
    generation = _live_data_generation(runtime, page_id)
    valid, stale = {}, []
    for rid in ids:
        try:
            result = _ensure_result_access(runtime, session, rid, page_id, revision,
                                           current_data_generation=generation)
        except Rejected as exc:
            if exc.details.get("reason") not in (
                    "measurement_reference_missing", "revision_changed", "data_generation_changed"):
                raise
            stale.append(rid)
            continue
        if result.get("source_id") != source_id:
            raise Rejected("stale_target", reason="source_changed", field=field, executed=False)
        if "scan_curve" in _committable_artifacts(result):
            raise invalid(field, "同一页面的 scan 或 profile 单曲线引用",
                          action="多区域扫描已支持同图。用包含所需区域的整组测量 result_id "
                                 "一次 commit_result，artifact 选 scan_curve，填写 criterion。"
                                 "若只有分散测量，先用原操作一次测完所需 regions，勿手抄数组或逐条建页。")
        if result.get("operation") not in ("scan", "profile") or not result.get("curve"):
            raise invalid(field, "同一页面的 scan 或 profile 单曲线引用")
        valid[rid] = result
    if stale:
        raise Rejected(
            "stale_target", field=field, reason="measurement_references_expired", executed=False,
            expired_result_ids=stale, valid_result_ids=list(valid),
            message="未登记曲线组。失效或缺失的引用为 " + "、".join(stale) + "。",
            next_action="按原区域重新 measure 失效项，保留 valid_result_ids 中的有效项，"
                        "使用更新后的整组引用和新 request_id 重试。")
    first_result = valid[ids[0]]
    first = first_result["curve"]
    axis = first.get("x_axis_key")
    unit = first.get("x_unit") or first_result["axis_info"].get(axis, {}).get("unit", "")
    operation = first_result["operation"]
    if spec.get("x_unit") not in (None, "", unit):
        raise invalid("params.curves.x_unit", f"沿用原始测量单位 {unit} 或省略此字段")
    lines, origins = [], []
    for item in series:
        rid = item["result_id"]
        result = valid[rid]
        curve = result["curve"]
        if (result["operation"] != operation or curve.get("x_axis_key") != axis
                or (curve.get("x_unit") or result["axis_info"].get(axis, {}).get("unit", "")) != unit):
            raise invalid(field, "同一测量方式、坐标轴和单位的曲线")
        lines.append({"label": item.get("label") or f"曲线 {len(lines) + 1}",
                      "x_data": list(curve["x"]), "y_data": list(curve["y"])})
        origins.append({"result_id": rid, "operation": operation, "evidence": result.get("evidence")})
    curves = dict(spec, series=lines, x_axis_key=axis, x_unit=unit)
    curves.setdefault("xlabel", first.get("xlabel") or "")
    curves.setdefault("ylabel", "Intensity")
    if any(line["x_data"] != lines[0]["x_data"] for line in lines[1:]):
        curves["x_match_policy"] = "per_curve"
    return dict(params, curves=curves, source_revision=revision, data_generation=generation,
                measured_series=origins)


def _active_indices_per_dim(mask: np.ndarray) -> List[Tuple[int, ...]]:
    out: List[Tuple[int, ...]] = []
    for dim in range(mask.ndim):
        other = tuple(i for i in range(mask.ndim) if i != dim)
        active = np.nonzero(np.any(mask, axis=other) if other else mask)[0]
        out.append(tuple(int(i) for i in active.tolist()))
    return out


def _evaluate_review(runtime: Any, session: Any, target_result: Dict[str, Any],
                     review_spec: Mapping[str, Any], *, page_id: str, source_id: str,
                     revision: str, live_gen: Optional[int]) -> Dict[str, Any]:
    if not isinstance(review_spec, Mapping):
        raise invalid("review", "对象：{signal_id, control, expected, control_id?}")
    allowed_keys = {"signal_id", "control", "control_id", "expected"}
    extra_keys = sorted(str(k) for k in review_spec if k not in allowed_keys)
    if extra_keys:
        raise Rejected("invalid_arguments", reason="unexpected_field", field="review", executed=False,
                       message=f"review 不接受自报或未知字段：{', '.join(extra_keys)}。",
                       next_action="只提供 signal_id、control、expected 和按需的 control_id；统计量由宿主计算。")
    signal_id = str(review_spec.get("signal_id") or "").strip()
    control = str(review_spec.get("control") or "").strip()
    expected = str(review_spec.get("expected") or "").strip()
    control_id_raw = review_spec.get("control_id")
    control_id = str(control_id_raw or "").strip() if control_id_raw is not None else ""
    if not signal_id:
        raise invalid("review.signal_id", "非空 stats 结果编号")
    if control not in ("border", "region", "layer"):
        raise invalid("review.control", "border / region / layer")
    if expected not in ("higher", "lower"):
        raise invalid("review.expected", "higher / lower")
    if control == "border" and control_id:
        raise invalid("review.control_id", "control=border 时禁止传 control_id")
    if control in ("region", "layer") and not control_id:
        raise invalid("review.control_id", "control=region 或 layer 时必须提供对照 stats 的 control_id")

    def review_stats(rid, field, label):
        try:
            return _ensure_result_access(runtime, session, rid, page_id, revision,
                                         current_data_generation=live_gen, label=label)
        except Rejected as exc:
            if exc.details.get("reason") != "measurement_reference_missing":
                raise
            raise Rejected(
                exc.code, field=f"review.{field}", reason="measurement_reference_missing",
                message=f"找不到{label}。{field} 需要 stats 的 result_id，不能用框号、峰号或页面 ID。",
                next_action="先核对本页已有的统计回执，缺失时在原区域调用 measure(operation='stats')。"
                            "原样使用成功回执的 result_id。若只需预览，可省略 review。",
                executed=False, retryable=False) from exc

    target_id = str(target_result.get("result_id") or "")
    sig_result = review_stats(signal_id, "signal_id", "候选统计结果")
    if sig_result.get("operation") != "stats":
        raise Rejected("invalid_arguments", reason="signal_not_stats", field="review.signal_id", executed=False,
                       message="signal_id 必须引用成功的 stats 测量结果。")

    sig_int = sig_result.get("_internal") or {}
    tgt_int = target_result.get("_internal") or {}
    sig_mask = sig_int.get("mask")
    tgt_mask = tgt_int.get("mask")
    sig_roles = list(sig_int.get("roles") or ())
    tgt_roles = list(tgt_int.get("roles") or ())

    reasons: List[str] = []
    scope_note: Optional[str] = None
    covered_frame_index: Optional[int] = None

    # Control stats & comparability check
    ctrl_result: Optional[Dict[str, Any]] = None
    ctrl_mean: Optional[float] = None
    ctrl_count = 0
    if control == "border":
        border_summary = sig_int.get("border_summary")
        border_mask = sig_int.get("border_mask")
        if border_summary is None or border_mask is None:
            reasons.append("missing_border_control")
        else:
            ctrl_count = int(border_summary.get("count") or 0)
            raw_cm = border_summary.get("mean")
            ctrl_mean = float(raw_cm) if raw_cm is not None and np.isfinite(raw_cm) else None
            if ctrl_count == 0 or ctrl_mean is None:
                reasons.append("empty_control")
            elif isinstance(sig_mask, np.ndarray) and border_mask.shape == sig_mask.shape and np.any(sig_mask & border_mask):
                reasons.append("overlap")
    else:
        ctrl_result = review_stats(control_id, "control_id", "对照统计结果")
        if ctrl_result.get("operation") != "stats":
            raise Rejected("invalid_arguments", reason="control_not_stats", field="review.control_id", executed=False,
                           message="control_id 必须引用成功的 stats 测量结果。")
        ctrl_int = ctrl_result.get("_internal") or {}
        ctrl_mask = ctrl_int.get("mask")
        ctrl_roles = list(ctrl_int.get("roles") or ())
        ctrl_count = int(ctrl_int.get("count") or 0)
        raw_cm = ctrl_int.get("mean")
        ctrl_mean = float(raw_cm) if raw_cm is not None and np.isfinite(raw_cm) else None
        if ctrl_count == 0 or ctrl_mean is None:
            reasons.append("empty_control")
        # Same sampling condition checks
        if (sig_int.get("grid_shape") != ctrl_int.get("grid_shape")
                or sig_roles != ctrl_roles
                or sig_int.get("coords_digest") != ctrl_int.get("coords_digest")):
            reasons.append("grid_mismatch")
        if (abs(float(sig_int.get("rotation_deg") or 0.0) - float(ctrl_int.get("rotation_deg") or 0.0)) >= 1e-6
                or bool(sig_int.get("e_flipped", False)) != bool(ctrl_int.get("e_flipped", False))):
            reasons.append("transform_mismatch")
        if (sig_int.get("frame_index") != ctrl_int.get("frame_index")
                or sig_int.get("time_interval") != ctrl_int.get("time_interval")):
            reasons.append("frame_mismatch")
        if (isinstance(sig_mask, np.ndarray) and isinstance(ctrl_mask, np.ndarray)
                and sig_mask.shape == ctrl_mask.shape):
            if np.any(sig_mask & ctrl_mask):
                reasons.append("overlap")
            sig_active = _active_indices_per_dim(sig_mask)
            ctrl_active = _active_indices_per_dim(ctrl_mask)
            roi_axes = list(sig_int.get("roi_axes") or [k for k in ("X", "Y") if k in sig_roles] or sig_roles[:2])
            if control == "region":
                non_roi_dims = [i for i, r in enumerate(sig_roles) if r not in roi_axes]
                for dim in non_roi_dims:
                    if sig_active[dim] != ctrl_active[dim]:
                        reasons.append("condition_mismatch")
                        break
            elif control == "layer":
                normal_candidates = [i for i, r in enumerate(sig_roles) if r not in roi_axes]
                if len(normal_candidates) != 1:
                    reasons.append("condition_mismatch")
                else:
                    nd = normal_candidates[0]
                    # Non-normal spatial mask must match identically.
                    sig_plane = np.any(sig_mask, axis=nd)
                    ctrl_plane = np.any(ctrl_mask, axis=nd)
                    if not np.array_equal(sig_plane, ctrl_plane):
                        reasons.append("condition_mismatch")
                    if sig_active[nd] == ctrl_active[nd]:
                        reasons.append("same_layer_interval")
        else:
            reasons.append("grid_mismatch")

    # Candidate-to-target alignment (when result_id != signal_id)
    if target_id != signal_id:
        tgt_is_scan = bool(tgt_int.get("is_scan", False))
        if (tgt_int.get("grid_shape") != sig_int.get("grid_shape")
                or tgt_roles != sig_roles
                or tgt_int.get("coords_digest") != sig_int.get("coords_digest")):
            reasons.append("candidate_target_grid_mismatch")
        elif (abs(float(tgt_int.get("rotation_deg") or 0.0) - float(sig_int.get("rotation_deg") or 0.0)) >= 1e-6
              or bool(tgt_int.get("e_flipped", False)) != bool(sig_int.get("e_flipped", False))):
            reasons.append("candidate_target_transform_mismatch")
        elif tgt_is_scan:
            sig_frame = sig_int.get("frame_index")
            tgt_fc = int(tgt_int.get("frame_count") or 0)
            if sig_frame is None or not (0 <= int(sig_frame) < tgt_fc):
                reasons.append("candidate_frame_unverifiable")
            else:
                scope_note = "single_frame_only"
                covered_frame_index = int(sig_frame)
            if isinstance(sig_mask, np.ndarray) and isinstance(tgt_mask, np.ndarray) and sig_mask.shape == tgt_mask.shape:
                if not np.all(tgt_mask | ~sig_mask):
                    reasons.append("candidate_target_mismatch")
            else:
                reasons.append("candidate_target_mismatch")
        else:
            if (tgt_int.get("frame_index") != sig_int.get("frame_index")
                    or tgt_int.get("time_interval") != sig_int.get("time_interval")):
                reasons.append("candidate_target_frame_mismatch")
            if isinstance(sig_mask, np.ndarray) and isinstance(tgt_mask, np.ndarray) and sig_mask.shape == tgt_mask.shape:
                if not np.all(tgt_mask | ~sig_mask):
                    reasons.append("candidate_target_mismatch")
            else:
                reasons.append("candidate_target_mismatch")

    # Visual alignment check (signal and target)
    sig_visual = str(sig_int.get("visual_status") or "not_used")
    tgt_visual = str(tgt_int.get("visual_status") or "not_used")
    if sig_visual == "mismatch" or tgt_visual == "mismatch":
        visual_status = "mismatch"
        reasons.append("visual_mismatch")
    elif sig_visual == "unverifiable" or tgt_visual == "unverifiable":
        visual_status = "unverifiable"
        reasons.append("visual_unverifiable")
    elif sig_visual == "aligned" or tgt_visual == "aligned":
        visual_status = "aligned"
    else:
        visual_status = "not_used"

    # Compute unrounded delta_mean
    sig_count = int(sig_int.get("count") or 0)
    raw_sm = sig_int.get("mean")
    sig_mean = float(raw_sm) if raw_sm is not None and np.isfinite(raw_sm) else None
    if sig_count == 0 or sig_mean is None:
        reasons.append("empty_signal")

    delta_mean: Optional[float] = None
    if sig_mean is not None and ctrl_mean is not None:
        delta_mean = float(sig_mean - ctrl_mean)

    # Deduplicate reasons preserving order
    unique_reasons = list(dict.fromkeys(reasons))

    blocking_inconclusive = {
        "missing_border_control", "empty_control", "empty_signal", "overlap",
        "grid_mismatch", "transform_mismatch", "frame_mismatch", "condition_mismatch",
        "same_layer_interval", "candidate_target_grid_mismatch",
        "candidate_target_transform_mismatch", "candidate_frame_unverifiable",
        "candidate_target_frame_mismatch", "candidate_target_mismatch",
        "visual_mismatch", "visual_unverifiable",
    }
    if any(r in blocking_inconclusive for r in unique_reasons) or delta_mean is None:
        status = "inconclusive"
    elif delta_mean == 0.0:
        unique_reasons.append("equal_means")
        status = "inconclusive"
    elif (expected == "higher" and delta_mean > 0.0) or (expected == "lower" and delta_mean < 0.0):
        status = "supports"
    else:
        unique_reasons.append("opposite_direction")
        status = "contradicts"

    if status == "supports":
        next_action = "当前均值方向符合预期，仅支持该条强度比较；物理解释仍须标注范围与局限。"
    elif status == "contradicts":
        next_action = "实测均值方向与预期相反；请保留候选差异并核查，或征得用户决定后再登记。"
    else:
        next_action = "证据不足以支持或反驳预期；请按 reasons 补测有效对照或核对取样条件。"

    review_id = "rev-" + uuid.uuid4().hex[:12]
    reviews = getattr(runtime, "_reviews", None)
    if reviews is None:
        reviews = {}
        runtime._reviews = reviews
    review_record: Dict[str, Any] = {
        "review_id": review_id,
        "caller_id": _caller_id(runtime),
        "session_id": _session_id(session),
        "source_id": source_id,
        "page_id": page_id,
        "revision": revision,
        "data_generation": live_gen if live_gen is not None else target_result.get("data_generation"),
        "result_id": target_id,
        "signal_id": signal_id,
        "control": control,
        "control_id": control_id or None,
        "expected": expected,
        "signal_count": sig_count,
        "signal_mean": sig_mean,
        "control_count": ctrl_count,
        "control_mean": ctrl_mean,
        "delta_mean": delta_mean,
        "visual_status": visual_status,
        "status": status,
        "reasons": unique_reasons,
        "next_action": next_action,
        "created": time.time(),
    }
    if scope_note:
        review_record["scope_note"] = scope_note
        review_record["covered_frame_index"] = covered_frame_index
    reviews[review_id] = review_record

    # Update unresolved conflicts per (session_id, result_id)
    conflicts = getattr(runtime, "_unresolved_conflicts", None)
    if conflicts is None:
        conflicts = {}
        runtime._unresolved_conflicts = conflicts
    conflict_key = (_session_id(session), target_id)
    if status in ("contradicts", "inconclusive"):
        conflicts[conflict_key] = {
            "review_id": review_id,
            "result_id": target_id,
            "signal_id": signal_id,
            "control": control,
            "control_id": control_id or None,
            "expected": expected,
            "status": status,
            "signal_mean": sig_mean,
            "control_mean": ctrl_mean,
            "delta_mean": delta_mean,
            "reasons": list(unique_reasons),
            "next_action": next_action,
        }
        # New dispute resets any previous override for this result_id.
        overrides = getattr(runtime, "_dispute_overrides", None)
        if isinstance(overrides, set):
            overrides.discard(conflict_key)
    else:
        conflicts.pop(conflict_key, None)

    public_review = {
        k: v for k, v in review_record.items()
        if k not in ("caller_id", "session_id", "created")
    }
    return public_review


def preview(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    result_id = str(args.get("result_id") or "")
    args = resolve_result_target(runtime, session, args)
    _page, source_id, page_id, revision = _target(runtime, session, args)
    live_gen = _live_data_generation(runtime, page_id)
    result = _ensure_result_access(runtime, session, result_id, page_id, revision,
                                   current_data_generation=live_gen, label="临时结果")
    _check_revision(args.get("revision"), revision)
    payload: Dict[str, Any] = {
        "ok": True,
        "result_id": result_id,
        "source_id": source_id,
        "page_id": page_id,
        "revision": revision,
        "operation": result.get("operation"),
        "measured": result.get("measured"),
        "evidence": result.get("evidence"),
        "committable_artifacts": _committable_artifacts(result),
    }
    if args.get("review") is not None:
        payload["review"] = _evaluate_review(
            runtime, session, result, args["review"],
            page_id=page_id, source_id=source_id, revision=revision, live_gen=live_gen,
        )
    if args.get("image"):
        png, metadata = _render_result_png(result)
        image_id = "img-" + uuid.uuid4().hex[:16]
        runtime._images[image_id] = png
        runtime._plot_refs[image_id] = {
            "image_id": image_id,
            "caller_id": _caller_id(runtime),
            "session_id": _session_id(session),
            "page_id": page_id,
            "source_id": source_id,
            "revision": revision,
            "data_generation": live_gen if live_gen is not None else result.get("data_generation"),
            "panels": (),
            "result_id": result_id,
            "created": time.time(),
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
        "x_unit": str(curve.get("x_unit") or ""),
        "x_data": [float(v) if np.isfinite(v) else None
                   for v in np.asarray(curve.get("x"), dtype=np.float64).tolist()],
        "y_data": [float(v) if v is not None and np.isfinite(v) else None
                   for v in np.asarray(curve.get("y"), dtype=np.float64).tolist()],
    }


def commit_result(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    result_id = str(args.get("result_id") or "")
    artifact = str(args.get("artifact") or "").strip()
    criterion = str(args.get("criterion") or "").strip()
    request_id = str(args.get("request_id") or "")
    review_id = str(args.get("review_id") or "").strip()
    if artifact not in ("slice_xy", "slice_xz", "slice_yz", "slice_dos", "scan_curve"):
        raise invalid("artifact", "slice_xy / slice_xz / slice_yz / slice_dos / scan_curve")
    if not criterion:
        raise invalid("criterion", "非空判据")
    if not request_id:
        raise invalid("request_id", "唯一请求 ID")
    args = resolve_result_target(runtime, session, args)
    page, source_id, page_id, revision = _target(runtime, session, args)
    live_gen = _live_data_generation(runtime, page_id)
    result = _ensure_result_access(runtime, session, result_id, page_id, revision,
                                   current_data_generation=live_gen, label="临时测量结果")
    _check_revision(args.get("revision"), revision)

    def _commit() -> Dict[str, Any]:
        committed = getattr(runtime, "_committed_results", None)
        if committed is None:
            committed = {}
            runtime._committed_results = committed
        key = (result_id, artifact)
        sid = _session_id(session)
        conflicts = getattr(runtime, "_unresolved_conflicts", {}) or {}
        overrides = getattr(runtime, "_dispute_overrides", set()) or set()
        unresolved = conflicts.get((sid, result_id))
        review_summary: Optional[Dict[str, Any]] = None
        verification_status = "numeric_only"
        dispute_note: Optional[Dict[str, Any]] = None

        if review_id:
            rev = (getattr(runtime, "_reviews", {}) or {}).get(review_id)
            if rev is None:
                raise Rejected("not_found", field="review_id", executed=False,
                               message=f"找不到复核记录 {review_id}，请重新调用 preview(review=...)。")
            _check_ref_owner(rev, runtime, session, "复核记录")
            if str(rev.get("result_id") or "") != result_id:
                raise Rejected("invalid_arguments", reason="review_result_mismatch", field="review_id",
                               executed=False, message="该复核记录不属于当前 result_id。")
            if (str(rev.get("page_id") or "") != page_id
                    or str(rev.get("revision") or "") != revision
                    or (live_gen is not None and rev.get("data_generation") is not None
                        and int(rev.get("data_generation")) != int(live_gen))):
                raise Rejected("stale_target", reason="review_expired", field="review_id", executed=False,
                               next_action="页面或数据已变更，请重新 measure 并复核。")
            # Re-verify signal/control references still belong to this caller and match current page/revision/gen.
            _ensure_result_access(runtime, session, str(rev.get("signal_id") or ""), page_id, revision,
                                  current_data_generation=live_gen, label="候选统计结果")
            if rev.get("control_id"):
                _ensure_result_access(runtime, session, str(rev.get("control_id")), page_id, revision,
                                      current_data_generation=live_gen, label="对照统计结果")
            review_summary = {
                k: v for k, v in rev.items()
                if k not in ("caller_id", "session_id", "created")
            }
            if rev.get("status") == "supports":
                verification_status = "supported_numeric_check"
            else:
                verification_status = "numeric_only_with_unresolved_dispute"
                dispute_note = dict(unresolved) if isinstance(unresolved, Mapping) else dict(review_summary)
        elif unresolved is not None:
            verification_status = "numeric_only_with_unresolved_dispute"
            dispute_note = dict(unresolved)

        evidence_summary = result.get("evidence")
        title = str(getattr(page, "title", "") or "Result")
        if result.get("operation") in ("scan_peaks", "scan_quantile") or artifact == "scan_curve":
            if artifact != "scan_curve" or not result.get("scan_curves"):
                raise invalid("artifact", "逐帧峰位与能量分位数只能提交为 scan_curve")
            lines = result["scan_curves"]
            params = {"criterion": criterion, "source_page_id": page_id, "verification_status": verification_status,
                      "evidence": evidence_summary, "measurement": result["measured"]}
            if len(lines["series"]) == 1:
                page_kind = "builtin:generic_curve"
                params["base_curve"] = {**{k: v for k, v in lines.items() if k != "series"},
                                        **lines["series"][0], "x_axis_key": result["curve"]["x_axis_key"]}
            else:
                page_kind = "builtin:generic_curves"
                params["curves"] = lines
            page_title = f"{lines['ylabel']} · {title}"[:60]
        elif artifact == "slice_dos":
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
                "verification_status": verification_status,
            }
            if evidence_summary is not None:
                params["evidence"] = evidence_summary
            if review_summary is not None:
                params["review"] = review_summary
            if dispute_note is not None:
                params["unresolved_dispute"] = dispute_note
            page_kind = "builtin:slice_dos"
            page_title = f"切片积分 · {title}"[:60]
        else:
            map_spec = result.get("map")
            expected_axes = _MAP_AXES[artifact]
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
                "verification_status": verification_status,
            }
            if evidence_summary is not None:
                params["evidence"] = evidence_summary
            if review_summary is not None:
                params["review"] = review_summary
            if dispute_note is not None:
                params["unresolved_dispute"] = dispute_note
            page_kind = "builtin:generic_map2d"
            page_title = f"二维结果 · {title}"[:60]
        # Guard re-entrant writes with a different request_id and lost workspace replies.
        with runtime._request_lock:
            if key in committed:
                if not committed[key]:
                    return failure("write_unknown", reason="registration_pending", retryable=False,
                                   next_action="登记可能已执行，请用 get_workspace 核对，勿自动重试。")
                return failure(
                    "repeated_operation", message="这个临时结果与产物已经提交过。", executed=False,
                    retryable=False, next_action="用原回执的 result_page_id 调用 describe_page 核对已登记页。",
                )
            committed[key] = ""
        receipt = runtime.workspace.create_page(
            page_kind,
            source_id=source_id or None,
            parent_page_id=page_id,
            params=params,
            title=page_title,
            open_view=False,
            activate=False,
        )
        payload = _receipt_dict(receipt)
        if not payload.get("ok"):
            if receipt is None or payload.get("page_registered") or payload.get("page_id"):
                return failure("write_unknown", retryable=False,
                               next_action="未确认结果页登记状态，请先用 get_workspace 回读，勿重复提交。")
            committed.pop(key, None)
            return failure(str(payload.get("code") or "action_failed"), message=str(payload.get("message") or "创建结果页失败。"))
        new_page_id = str(payload.get("page_id") or "")
        if not new_page_id:
            return failure("write_unknown", retryable=False,
                           next_action="结果页回执缺少页号，请先用 get_workspace 回读，勿重复提交。")
        committed[key] = new_page_id
        out: Dict[str, Any] = {
            "ok": True,
            "code": "ok",
            "message": f"已登记 {artifact} 结果页。",
            "result_id": result_id,
            "artifact": artifact,
            "kind": artifact,
            "criterion": criterion,
            "verification_status": verification_status,
            "source_id": source_id,
            "page_id": new_page_id,
            "result_page_id": new_page_id,
            "source_page_id": page_id,
            "parent_page_id": page_id,
            "source_revision": revision,
            "page_registered": True,
            "view_opened": False,
            "focused": False,
        }
        # A new page has its own revision even while it has no view.
        try:
            result_revision = runtime.page_revision(new_page_id)
        except Exception:
            result_revision = None
        if result_revision:
            out["revision"] = result_revision
        else:
            out["next_action"] = "结果页已登记，请先用 result_page_id 调用 describe_page 读取版本，勿重复提交。"
        if evidence_summary is not None:
            out["evidence"] = evidence_summary
        if review_summary is not None:
            out["review_id"] = review_id
            out["review"] = review_summary
        if dispute_note is not None:
            out["unresolved_dispute"] = dispute_note
        return out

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


def _require_view(runtime: Any, page_id: str) -> str:
    view_id = _find_view_id(runtime, page_id)
    if not view_id:
        raise Rejected(
            "view_not_found", reason="view_required", field="page_id", executed=False,
            message="该操作需要目标页绑定的视图，当前页面仅已登记。",
            next_action="请用 manage_view(action='open', page_id=原页号, activate=false, request_id=新请求号)"
                        " 单独打开视图，再 inspect_controls。描述、数值测量或导出可直接指定 page_id。",
        )
    return view_id


def inspect_controls(runtime: Any, session: Any, args: Mapping[str, Any]) -> Dict[str, Any]:
    page, source_id, page_id, revision = _target(runtime, session, args)
    section = str(args.get("section") or "main")
    if section not in ("main", "widgets", "canvas", "denoise"):
        raise invalid("section", "main / widgets / canvas / denoise")
    view_id = _require_view(runtime, page_id) if section == "canvas" else _find_view_id(runtime, page_id)
    search = str(args.get("search") or "").strip().lower()
    params = _page_params(page)
    placeholder = _is_placeholder_page(runtime, page)
    controls: List[Dict[str, Any]] = []
    if section in ("main", "denoise"):
        for key in sorted(params):
            if section == "denoise" and "denoise" not in str(key).lower():
                continue
            control = _map_ui_control(str(key), params[key], section=section)
            if key == "scene" and is_scene(runtime, page):
                control["description"] = "用完整场景 JSON 替换（最多 4096 字符）。只调相机请使用相机动作。"
                if len(control["value"]) > 4096:
                    control.pop("value")
                    control.update(value_omitted=True, scene_summary=scene_summary(page))
            if placeholder:
                control["editable"] = False
                control["description"] = "缺失插件占位页只读参数，不能修改。"
            controls.append(control)
        if section == "main":
            for action_id, label in (
                ("action:refresh", "刷新目标视图"),
                ("action:activate", "激活目标页面"),
                ("action:duplicate", "复制目标页面并打开"),
            ):
                if not view_id and action_id == "action:refresh":
                    continue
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
            if not tool_id or not runtime._allows_action(provider):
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
        "view_bound": bool(view_id),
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


def _control_params(runtime, session, contribution, value, page_id, source_id):
    """A widget must address the inspected page, including when another session owns focus."""
    if not isinstance(value, dict) and value != "click":
        raise invalid("value", "插件控件需要 JSON 对象或 click")
    params = dict(value) if isinstance(value, dict) else {}
    schema = contribution.parameters_schema or {}
    fields = schema.get("properties") or {}
    required = schema.get("required") or ()
    if (params.get("page_id", page_id) != page_id or params.get("source_id", source_id) != source_id
            or params.get("view_id") and not any(v.view_id == params["view_id"] for v in runtime._page_views(page_id))):
        raise Rejected("stale_target", reason="control_target_mismatch", executed=False,
                       next_action="请用 inspect_controls 核对目标页。控件参数中的页面、来源和视图须与目标一致。")
    if "page_id" in fields:
        params["page_id"] = page_id
    if "source_id" in fields and source_id and ("page_id" not in fields or "source_id" in required):
        params["source_id"] = source_id
    if "view_id" in fields and ("page_id" not in fields or "view_id" in required) and not params.get("view_id"):
        params["view_id"] = _require_view(runtime, page_id)
    if not any(params.get(k) for k in ("page_id", "view_id", "source_id")):
        active = runtime.workspace.active_page()
        active_view = runtime.workspace.active_view()
        if (not runtime.can_access_page(session, getattr(active, "page_id", None))
                or not runtime.can_access_page(session, getattr(active_view, "page_id", None))
                or not runtime.can_access_source(session, getattr(active_view, "source_id", None))):
            raise Rejected("not_authorized", reason="implicit_target_not_granted", executed=False,
                           next_action="此工具只能使用当前焦点。请先核对目标页与本次授权范围。")
        # A parameterless, page-independent command may run over the same authorized source.
        # Do not synthesize unsupported target fields on its strictly empty schema.
        global_command = (not fields and contribution.applicable_page_kinds is None and source_id
                          and getattr(active, "source_id", None) == source_id)
        if active is not None and active.page_id != page_id and not global_command:
            raise Rejected("stale_target", reason="active_page_mismatch", executed=False,
                           next_action="该工具不能指定目标，当前焦点与控件页不同。请先核对目标页，勿对其他页面执行。")
    return params


def plugin_control_request(runtime, session, args):
    """Resolve a tool-backed widget against its actual page, before showing its permission card."""
    _, source, page, revision = _target(runtime, session, args)
    _check_revision(args.get("revision"), revision)
    name = str(args["control_id"]).strip().removeprefix("tool:")
    plugin = runtime._plugin_tools().get(name)
    if plugin is None:
        raise Rejected("not_authorized", reason="tool_unavailable", executed=False)
    params = _control_params(runtime, session, plugin, _parse_control_value(args.get("value")), page, source)
    return dict(tool_id=name, params=params, request_id=args.get("request_id")), (source, page, revision)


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
    provider = None
    if control_id.startswith("canvas_tool:"):
        from bandscope.contracts.services import EXT_CANVAS_TOOLS
        tool_id = control_id[len("canvas_tool:"):]
        provider = next((p for p in runtime.ctx.contributions(EXT_CANVAS_TOOLS) or ()
                         if p.tool_id == tool_id), None)
        if provider is None or not runtime._allows_action(provider):
            return failure("not_authorized", reason="tool_unavailable", executed=False)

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
            patch = {key: value}
            options = {}
            if is_scene(runtime, page):
                from bandscope.rendering.scene3d import normalize_scene

                if key != "scene":
                    raise invalid("control_id", "三维场景参数只接受 param:scene")
                try:
                    patch = {"scene": normalize_scene(value)}
                except ValueError as exc:
                    raise invalid("value", str(exc)) from exc
                options["expected_params_revision"] = page.provenance.get("params_revision", 0)
            receipt = workspace.update_page_params(page_id, patch, recompute=True, **options)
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
            view_id = _require_view(runtime, page_id)
            if runtime.canvas is None:
                return failure("input_unavailable", reason="canvas_unavailable", executed=False)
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
            payload.update({"source_id": source_id, "source_page_id": page_id, "control_id": control_id})
            if payload.get("page_registered") and not payload.get("view_opened"):
                payload.update(partial=True, executed=True, retryable=False,
                               next_action="副本已登记，可直接用返回的 page_id 读取或导出。请勿重复复制。")
            return payload
        if control_id.startswith("canvas_tool:"):
            tool_id = control_id[len("canvas_tool:"):]
            view_id = _require_view(runtime, page_id)
            if runtime.canvas is None:
                return failure("input_unavailable", reason="canvas_unavailable", executed=False)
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
            contribution = runtime._plugin_tools().get(name)
            if contribution is None:
                return failure("not_authorized", reason="tool_unavailable", executed=False)
            params_in = _control_params(runtime, session, contribution, value, page_id, source_id)
            call = tool_dispatch.current_call_context()
            context = {} if call is None else {
                "task_id": call.task_id, "caller": call.caller, "caller_id": call.caller_id,
                "call_id": call.call_id, "cancel_token": call.cancel_token, "mcp_grant": call.mcp_grant,
                "mcp_request_id": call.mcp_request_id,
            }
            result = runtime.execute_tool("run_plugin_action", {
                "tool_id": name, "params": params_in, "request_id": request_id,
            }, session_id=getattr(session, "id", None), record_call=False, **context)
            result = dict(result)
            result.setdefault("source_id", source_id)
            result.setdefault("page_id", page_id)
            result["control_id"] = control_id
            return result
        raise Rejected("invalid_arguments", field="control_id",
                       next_action="未知控件 id；请重新 inspect_controls。")

    # Contribution dispatch owns its request identity and must check live access on retries.
    if control_id.startswith("tool:"):
        return _run()
    return _idempotent(runtime, request_id, dict(args, page_id=page_id), _run, instance=provider)


# --------------------------------------------------------------------------- run_selection_edc


def _selection_entries(runtime: Any, page_id: str, params: Mapping[str, Any]) -> List[Dict[str, Any]]:
    entries: List[Dict[str, Any]] = []
    shell = runtime.shell
    if shell is not None:
        try:
            view_id = _find_view_id(runtime, page_id)
            receipt = shell.execute_command(
                "builtin.crop_selection:list_selections",
                page_id=page_id,
                **({"view_id": view_id} if view_id else {}),
            )
            if getattr(receipt, "ok", False):
                body = _receipt_dict(getattr(receipt, "result", None))
                raw = body.get("entries") if body.get("page_id", page_id) == page_id else None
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
        if not source_page_id:
            raise Rejected("source_unavailable", message="轴积分页缺少明确的三维来源页。", executed=False)
        parent, _, _, _ = _target(runtime, session, {"source_id": source_id, "page_id": source_page_id})
        source_snapshot = None
        if getattr(runtime, "data", None) is not None:
            try:
                source_snapshot = runtime.data.capture_view_data(
                    page_id=source_page_id, scope="displayed_current"
                )
            except Exception:
                source_snapshot = None
        if source_snapshot is None:
            source_snapshot = _snapshot(runtime, source_page_id)
        _validate_snapshot(parent, source_snapshot)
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
