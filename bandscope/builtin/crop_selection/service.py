# -*- coding: utf-8 -*-
"""``builtin.crop_selection.service``：公开按页选区快照、修订号校验、预览/提交分离与坐标换算服务。"""
from __future__ import annotations

import copy
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np

from bandscope.contracts.errors import ErrorCode, StalePluginInstanceError
from bandscope.contracts.services import CORE_DATA, CORE_WORKSPACE

CROP_SELECTION_SERVICE = "builtin.crop_selection.service"
EVENT_SELECTION_PREVIEW_CHANGED = "builtin.crop_selection.preview_changed"
EVENT_SELECTION_COMMITTED = "builtin.crop_selection.committed"


class CropSelectionService:
    """``builtin.crop_selection`` 的公开业务服务接口。"""

    def __init__(self, manager: Any, ctx: Any) -> None:
        self._manager = manager
        self._ctx = ctx
        self._lock = threading.RLock()
        self._revisions: Dict[str, int] = {}
        self._previews: Dict[str, Dict[str, Any]] = {}
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._revisions.clear()
            self._previews.clear()

    def health_check(self) -> bool:
        return not self._closed and not bool(getattr(self._manager, "_disposed", False))

    def _guard(self) -> None:
        if not self.health_check():
            raise StalePluginInstanceError("裁剪与框选服务已停用。")

    def _resolve_page_and_view(
        self, page_id: Optional[str] = None, view_id: Optional[str] = None
    ) -> tuple[str, str]:
        vid = str(view_id or "").strip()
        pid = str(page_id or "").strip()
        if not vid and not pid:
            vid = str(self._manager.active_view_id() or "")
        workspace = None
        try:
            workspace = self._ctx.get_service(CORE_WORKSPACE, required=False)
        except Exception:
            workspace = None
        if not pid and vid:
            page = self._manager._page_for_view(vid)
            pid = str(getattr(page, "page_id", "") or "")
        if not vid and pid and workspace is not None:
            try:
                for view in workspace.list_views() or ():
                    if str(getattr(view, "page_id", "") or "") == pid:
                        vid = str(getattr(view, "view_id", "") or "")
                        break
            except Exception:
                pass
        if not pid and workspace is not None:
            try:
                active = workspace.active_page()
                if active is not None:
                    pid = str(getattr(active, "page_id", "") or "")
            except Exception:
                pass
        return pid, vid

    def _current_revision(self, page_id: str) -> int:
        with self._lock:
            base = int(self._revisions.get(page_id, 0))
        if getattr(self._manager, "_controllers_ready", False):
            try:
                c_rev = int(self._manager._selection_controller.page_selections.creation_revision(page_id))
            except Exception:
                c_rev = 0
            return max(base, c_rev)
        return base

    def _bump_revision(self, page_id: str) -> int:
        with self._lock:
            nxt = self._current_revision(page_id) + 1
            self._revisions[page_id] = nxt
            return nxt

    def _axis_metadata_for_page(self, page_id: str, view_id: str) -> Dict[str, Any]:
        units: Dict[str, str] = {}
        axes_info: List[Dict[str, Any]] = []
        coord_sys = "physical"
        workspace = None
        data = None
        try:
            workspace = self._ctx.get_service(CORE_WORKSPACE, required=False)
            data = self._ctx.get_service(CORE_DATA, required=False)
        except Exception:
            pass
        page = None
        if workspace is not None and page_id:
            try:
                page = workspace.get_page(page_id)
            except Exception:
                page = None
        source_id = str(getattr(page, "source_id", "") or "") if page is not None else ""
        if data is not None and source_id and hasattr(data, "list_axes"):
            try:
                for ax in data.list_axes(source_id) or ():
                    role = str(getattr(ax, "role", "") or "").upper()
                    unit = str(getattr(ax, "unit", "") or "")
                    vals = np.asarray(getattr(ax, "values", ()), dtype=float).reshape(-1)
                    if role:
                        units[role] = unit
                    axes_info.append(
                        {
                            "role": role,
                            "label": str(getattr(ax, "label", "") or role),
                            "unit": unit,
                            "length": int(vals.size),
                            "min": float(np.min(vals)) if vals.size else 0.0,
                            "max": float(np.max(vals)) if vals.size else 0.0,
                        }
                    )
            except Exception:
                pass
        if all(not u for u in units.values()) and units:
            coord_sys = "index"
        return {
            "coordinate_system": coord_sys,
            "units": units,
            "axes": axes_info,
            "source_id": source_id or None,
        }

    @staticmethod
    def _extract_bounds_from_entry(entry: Mapping[str, Any]) -> Optional[List[float]]:
        sel = entry.get("selection")
        if not isinstance(sel, Mapping):
            return None
        bounds = sel.get("bounds")
        if isinstance(bounds, Mapping):
            ordered: List[float] = []
            for key in ("x", "y", "e", "X", "Y", "E"):
                pair = bounds.get(key)
                if isinstance(pair, (list, tuple)) and len(pair) == 2:
                    ordered.extend([float(pair[0]), float(pair[1])])
            if ordered:
                return ordered
        if isinstance(bounds, (list, tuple)) and len(bounds) in (4, 6):
            return [float(v) for v in bounds]
        for keys in (
            ("x0", "x1", "y0", "y1", "e0", "e1"),
            ("x_min", "x_max", "y_min", "y_max", "e_min", "e_max"),
            ("x0", "x1", "y0", "y1"),
            ("x_min", "x_max", "y_min", "y_max"),
        ):
            if all(k in sel and sel[k] is not None for k in keys):
                return [float(sel[k]) for k in keys]
        return None

    def _compute_mask(self, page_id: str, view_id: str, active_bounds: Optional[Sequence[float]]) -> Optional[np.ndarray]:
        if not active_bounds or len(active_bounds) not in (4, 6):
            return None
        try:
            data = self._ctx.get_service(CORE_DATA, required=False)
            if data is None:
                return None
            snap = data.capture_view_data(view_id=view_id or None, page_id=page_id or None, scope="page_raw")
            arr = np.asarray(snap.array)
            axes = list(getattr(snap, "axes", ()) or ())
            if arr.ndim == 2 and len(axes) >= 2:
                x = np.asarray(axes[0].values, dtype=float)
                y = np.asarray(axes[1].values, dtype=float)
                xlo, xhi = sorted((float(active_bounds[0]), float(active_bounds[1])))
                ylo, yhi = sorted((float(active_bounds[2]), float(active_bounds[3])))
                mx = (x >= xlo) & (x <= xhi)
                my = (y >= ylo) & (y <= yhi)
                if mx.size == arr.shape[0] and my.size == arr.shape[1]:
                    return np.outer(mx, my)
                if my.size == arr.shape[0] and mx.size == arr.shape[1]:
                    return np.outer(my, mx)
            elif arr.ndim == 3 and len(axes) >= 3 and len(active_bounds) == 6:
                x = np.asarray(axes[0].values, dtype=float)
                y = np.asarray(axes[1].values, dtype=float)
                e = np.asarray(axes[2].values, dtype=float)
                xlo, xhi = sorted((float(active_bounds[0]), float(active_bounds[1])))
                ylo, yhi = sorted((float(active_bounds[2]), float(active_bounds[3])))
                elo, ehi = sorted((float(active_bounds[4]), float(active_bounds[5])))
                mx = (x >= xlo) & (x <= xhi)
                my = (y >= ylo) & (y <= yhi)
                me = (e >= elo) & (e <= ehi)
                if (mx.size, my.size, me.size) == arr.shape:
                    return mx[:, None, None] & my[None, :, None] & me[None, None, :]
        except Exception:
            return None
        return None

    def get_selection_snapshot(
        self,
        page_id: Optional[str] = None,
        *,
        view_id: Optional[str] = None,
        include_mask: bool = False,
    ) -> Dict[str, Any]:
        """返回带修订号、坐标系、单位、边界与可选布尔掩膜的只读选区快照。"""
        self._guard()
        pid, vid = self._resolve_page_and_view(page_id, view_id)
        listing = self._manager.command_list_selections(view_id=vid or None, page_id=pid or None)
        entries = list(listing.get("entries") or ())
        active_id = listing.get("active_id")
        active_entry = None
        for entry in entries:
            if entry.get("selection_id") == active_id:
                active_entry = entry
                break
        if active_entry is None and entries:
            active_entry = entries[0]
        active_bounds = self._extract_bounds_from_entry(active_entry) if active_entry is not None else None
        axis_meta = self._axis_metadata_for_page(pid, vid)
        rev = self._current_revision(pid)
        mask = self._compute_mask(pid, vid, active_bounds) if include_mask else None
        return {
            "ok": bool(pid),
            "page_id": pid or None,
            "view_id": vid or None,
            "revision": rev,
            "active_id": active_id,
            "coordinate_system": axis_meta["coordinate_system"],
            "units": axis_meta["units"],
            "axes": axis_meta["axes"],
            "bounds": list(active_bounds) if active_bounds is not None else None,
            "mask": mask,
            "entries": copy.deepcopy(entries),
        }

    def preview_selection(
        self,
        page_id: Optional[str],
        bounds: Sequence[float],
        *,
        selection_id: Optional[int] = None,
        view_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """发送选区预览事件，不改写正式选区列表，也不递增正式修订号。"""
        self._guard()
        pid, vid = self._resolve_page_and_view(page_id, view_id)
        coords = [float(v) for v in bounds]
        rev = self._current_revision(pid)
        payload = {
            "page_id": pid or None,
            "view_id": vid or None,
            "selection_id": selection_id,
            "bounds": coords,
            "revision": rev,
            "preview": True,
        }
        with self._lock:
            self._previews[pid] = dict(payload)
        self._manager._publish(EVENT_SELECTION_PREVIEW_CHANGED, payload)
        return {"ok": True, **payload}

    def commit_selection_update(
        self,
        page_id: Optional[str] = None,
        *,
        expected_revision: Optional[int] = None,
        op: str = "add",
        selection_id: Optional[int] = None,
        bounds: Optional[Sequence[float]] = None,
        name: Optional[str] = None,
        full_axes: Optional[Sequence[str]] = None,
        view_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """校验预期修订号后提交正式选区变更，成功后递增修订号并广播 committed 事件。"""
        self._guard()
        pid, vid = self._resolve_page_and_view(page_id, view_id)
        if not pid:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": "未找到目标页面。"}
        current_rev = self._current_revision(pid)
        if expected_revision is not None and int(expected_revision) != current_rev:
            return {
                "ok": False,
                "code": ErrorCode.REVISION_CONFLICT.value,
                "message": f"页面选区修订号冲突：预期 {expected_revision}，当前为 {current_rev}。",
                "expected_revision": int(expected_revision),
                "current_revision": current_rev,
                "page_id": pid,
            }
        action = str(op or "add").strip().lower()
        if action == "add":
            res = self._manager.command_add_selection(
                view_id=vid or None,
                page_id=pid,
                bounds=list(bounds) if bounds is not None else None,
                name=name,
                full_axes=list(full_axes) if full_axes is not None else None,
            )
        elif action == "update":
            res = self._manager.command_update_selection(
                view_id=vid or None,
                page_id=pid,
                selection_id=selection_id,
                bounds=list(bounds) if bounds is not None else None,
                name=name,
                full_axes=list(full_axes) if full_axes is not None else None,
            )
        elif action == "remove":
            res = self._manager.command_remove_selection(
                view_id=vid or None, page_id=pid, selection_id=selection_id
            )
        elif action == "clear":
            res = self._manager.command_clear_selections(view_id=vid or None, page_id=pid)
        elif action == "activate":
            res = self._manager.command_activate_selection(
                view_id=vid or None, page_id=pid, selection_id=selection_id
            )
        else:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": f"不支持的操作：{op}"}
        if not bool(res.get("ok", False)):
            return dict(res)
        new_rev = self._bump_revision(pid)
        snapshot = self.get_selection_snapshot(pid, view_id=vid or None)
        self._manager._publish(
            EVENT_SELECTION_COMMITTED,
            {
                "page_id": pid,
                "view_id": vid or None,
                "op": action,
                "revision": new_rev,
                "active_id": snapshot.get("active_id"),
                "count": len(snapshot.get("entries") or ()),
            },
        )
        out = dict(res)
        out["revision"] = new_rev
        out["snapshot"] = snapshot
        return out

    def remap_selections(
        self,
        page_ids: Sequence[str],
        old_coords: Mapping[str, Any],
        new_coords: Mapping[str, Any],
        *,
        clear: bool = False,
    ) -> Dict[str, Any]:
        """在切换轴或定标后按物理坐标换算选区，递增修订号并广播 committed 事件。"""
        self._guard()
        res = self._manager.remap_page_geometry(
            list(page_ids or ()),
            dict(old_coords or {}),
            dict(new_coords or {}),
            clear=bool(clear),
        )
        if not bool(res.get("ok", False)):
            return dict(res)
        revisions: Dict[str, int] = {}
        for pid in page_ids or ():
            key = str(pid)
            new_rev = self._bump_revision(key)
            revisions[key] = new_rev
            self._manager._publish(
                EVENT_SELECTION_COMMITTED,
                {"page_id": key, "op": "remap", "revision": new_rev},
            )
        out = dict(res)
        out["revisions"] = revisions
        return out
