# -*- coding: utf-8 -*-
"""``builtin.local_enhancement.service``：公开局部增强区域快照、锁定状态、批量更新回执与从选区显式创建接口。"""
from __future__ import annotations

import copy
import math
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence

from bandscope.contracts.errors import ErrorCode, StalePluginInstanceError
from bandscope.core.local_enhancement import geometry, logical_bounds, physical_bounds, update_region_bounds

LOCAL_ENHANCEMENT_SERVICE = "builtin.local_enhancement.service"
EVENT_REGIONS_CHANGED = "builtin.local_enhancement.regions_changed"
CROP_SELECTION_SERVICE_ID = "builtin.crop_selection.service"


def _physical_limits(context, bounds):
    """外部边界采用该页的物理轴，内部区域保留逻辑采样位置。"""
    axes = tuple(str(axis).lower() for axis in geometry(context)[0])
    if isinstance(bounds, Mapping):
        pairs = {str(k).lower(): v for k, v in bounds.items()}
        if len(bounds) != len(axes) or set(pairs) != set(axes) or any(
            not isinstance(pair, (list, tuple)) or len(pair) != 2 for pair in pairs.values()
        ):
            raise ValueError("需要逐轴提供一对物理边界：" + "、".join(axes))
        bounds = [value for axis in axes for value in pairs[axis]]
    if isinstance(bounds, (str, bytes)) or len(bounds) != 2 * len(axes):
        raise ValueError("区域边界维度与目标页面不符。")
    values = tuple(float(v) for v in bounds)
    if not all(map(math.isfinite, values)) or any(a > b for a, b in zip(values[::2], values[1::2])):
        raise ValueError("区域边界必须是有序的有限坐标。")
    return values


def _region_copy(context, region):
    result = copy.deepcopy(dict(region))
    axes = geometry(context)[0]
    values = physical_bounds(context, region["bounds"])
    result["physical_bounds"] = {
        str(key).lower(): list(values[2*i:2*i+2]) for i, key in enumerate(axes)
    }
    return result


class LocalEnhancementService:
    """``builtin.local_enhancement`` 的公开业务服务接口。"""

    def __init__(self, runtime: Any, ctx: Any) -> None:
        self._runtime = runtime
        self._ctx = ctx
        self._lock = threading.RLock()
        self._closed = False

    def close(self) -> None:
        with self._lock:
            self._closed = True

    def health_check(self) -> bool:
        return not self._closed and not bool(getattr(self._runtime, "_closed", False))

    def _guard(self) -> None:
        if not self.health_check():
            raise StalePluginInstanceError("局部增强服务已停用。")

    def _resolve_page_context_state(self, page_id: Optional[str] = None, *, create: bool = False):
        page = None
        if page_id is not None:
            page = self._runtime._page_by_id_exact(page_id)
            if page is None:
                return None
        return self._runtime._with_active(create=create, page=page)

    @staticmethod
    def _is_region_locked(state: Mapping[str, Any], region: Mapping[str, Any]) -> bool:
        if bool(region.get("locked", False)):
            return True
        if region.get("locked_range") is not None:
            return True
        if state.get("background_locked_range") is not None:
            return True
        return False

    def get_regions_snapshot(self, page_id: Optional[str] = None) -> Dict[str, Any]:
        """返回指定页的局部增强区域、目标、样式与锁定状态快照。"""
        self._guard()
        card = self._runtime.card_state(page_id=page_id) or {}
        current = self._resolve_page_context_state(page_id, create=False)
        regions_out: List[Dict[str, Any]] = []
        pid = str(page_id or "")
        global_locked = bool(card.get("locked", False))
        if current is not None:
            page, context, state = current
            pid = str(getattr(page, "page_id", "") or pid)
            for reg in state.get("regions") or ():
                if not isinstance(reg, Mapping):
                    continue
                item = _region_copy(context, reg)
                item["locked"] = self._is_region_locked(state, reg)
                regions_out.append(item)
        else:
            for reg in card.get("regions") or ():
                if isinstance(reg, Mapping):
                    regions_out.append(copy.deepcopy(dict(reg)))
        return {
            "ok": bool(card.get("available", False) or current is not None),
            "page_id": pid or None,
            "available": bool(card.get("available", False)),
            "selected_id": card.get("selected_id"),
            "locked": global_locked,
            "at_limit": bool(card.get("at_limit", False)),
            "regions": regions_out,
        }

    def set_region_lock(
        self,
        page_id: Optional[str] = None,
        *,
        region_id: Optional[str] = None,
        locked: bool = True,
    ) -> Dict[str, Any]:
        """锁定或解锁单个区域（传 region_id）或全部区域（省略 region_id）。"""
        self._guard()
        if region_id is None:
            page = self._runtime.page_for_reference(page_id=page_id)
            if page is None:
                return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": "未找到目标页面。"}
            pid = page.page_id
            if not self._runtime.toggle_lock(bool(locked), page_id=pid):
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "page_id": pid}
            self._runtime._publish(
                EVENT_REGIONS_CHANGED,
                {"page_id": pid, "op": "lock_all", "locked": bool(locked)},
            )
            return {"ok": True, "page_id": pid, "locked": bool(locked)}

        current = self._resolve_page_context_state(page_id, create=False)
        if current is None:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": "未找到目标页面。"}
        page, _context, state = current
        pid = str(getattr(page, "page_id", "") or "")
        target_id = str(region_id)
        found = None
        for reg in state.get("regions") or ():
            if str(reg.get("region_id") or "") == target_id:
                found = reg
                break
        if found is None:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": f"未找到区域：{target_id}"}
        found["locked"] = bool(locked)
        if not locked:
            found.pop("locked_range", None)
        self._runtime.notify_page_changed(page, state)
        self._runtime.sync_views_for_page(pid)
        self._runtime.sync_cards()
        self._runtime._publish(
            EVENT_REGIONS_CHANGED,
            {"page_id": pid, "op": "lock_region", "region_id": target_id, "locked": bool(locked)},
        )
        return {"ok": True, "page_id": pid, "region_id": target_id, "locked": bool(locked)}

    def batch_update_regions(
        self,
        page_id: Optional[str] = None,
        updates: Sequence[Mapping[str, Any]] = (),
        *,
        respect_locks: bool = True,
    ) -> Dict[str, Any]:
        """批量更新区域名称、边界或样式，返回逐项回执；锁定区域严格保持不变。"""
        self._guard()
        current = self._resolve_page_context_state(page_id, create=False)
        if current is None:
            return {
                "ok": False,
                "code": ErrorCode.NO_SOURCE_PAGE.value,
                "message": "未找到目标页面或尚未创建局部增强区域。",
                "updated_ids": [],
                "skipped_locked_ids": [],
                "errors": [],
            }
        page, context, state = current
        pid = str(getattr(page, "page_id", "") or "")
        region_map = {
            str(reg.get("region_id") or ""): reg
            for reg in (state.get("regions") or ())
            if isinstance(reg, Mapping)
        }
        updated_ids: List[str] = []
        skipped_locked_ids: List[str] = []
        errors: List[Dict[str, Any]] = []

        for item in updates or ():
            if not isinstance(item, Mapping):
                continue
            rid = str(item.get("region_id") or "").strip()
            reg = region_map.get(rid)
            if reg is None:
                errors.append({"region_id": rid, "code": ErrorCode.INVALID_PARAMS.value, "message": f"区域 {rid} 不存在。"})
                continue
            if respect_locks and self._is_region_locked(state, reg):
                skipped_locked_ids.append(rid)
                continue
            changed = False
            if "bounds" in item and item["bounds"] is not None:
                try:
                    values = _physical_limits(context, item["bounds"])
                    update_region_bounds(reg, logical_bounds(context, values))
                    changed = True
                except (TypeError, ValueError, OverflowError) as exc:
                    errors.append({"region_id": rid, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc)})
                    continue
            if "name" in item and item["name"] is not None:
                reg["name"] = str(item["name"]).strip() or reg.get("name", rid)
                changed = True
            if "display_style" in item and isinstance(item["display_style"], Mapping):
                style = dict(reg.get("display_style") or {})
                style.update(copy.deepcopy(dict(item["display_style"])))
                reg["display_style"] = style
                changed = True
            if "colormap" in item and item["colormap"] is not None:
                reg["colormap"] = str(item["colormap"]).strip()
                changed = True
            if changed:
                updated_ids.append(rid)

        if updated_ids:
            state["revision"] = int(state.get("revision", 0)) + 1
            self._runtime.stats.invalidate(pid)
            self._runtime.notify_page_changed(page, state)
            self._runtime.sync_views_for_page(pid)
            self._runtime.sync_cards()
            self._runtime._publish(
                EVENT_REGIONS_CHANGED,
                {
                    "page_id": pid,
                    "op": "batch_update",
                    "updated_ids": list(updated_ids),
                    "skipped_locked_ids": list(skipped_locked_ids),
                },
            )
        return {
            "ok": len(errors) == 0,
            "page_id": pid,
            "updated_ids": updated_ids,
            "skipped_locked_ids": skipped_locked_ids,
            "errors": errors,
            "regions": self.get_regions_snapshot(page_id=pid)["regions"],
        }

    def create_region_from_selection(
        self,
        page_id: Optional[str] = None,
        *,
        selection_id: Optional[int] = None,
        bounds: Optional[Sequence[float]] = None,
        name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """显式根据当前选区（或显式边界）复制创建独立增强区域，后续选区改动互不影响。"""
        self._guard()
        page = self._runtime.page_for_reference(page_id=page_id)
        if page is None:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": "未找到目标页面。"}
        pid = page.page_id
        context = self._runtime.context_for(page)
        if context is None:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "目标页面没有可用数据。"}
        if selection_id is not None and (type(selection_id) is not int or bounds is not None):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "选区编号和边界须择一提供。"}
        if bounds is None:
            crop = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
            if crop is None:
                return {"ok": False, "code": ErrorCode.PLUGIN_PROVIDER_MISSING.value,
                        "message": "选区服务不可用，请显式传入 bounds。"}
            snap = crop.get_selection_snapshot(page_id=pid)
            sid = selection_id if selection_id is not None else snap.get("active_id")
            entry = next((e for e in snap.get("entries", ()) if e.get("selection_id") == sid), None)
            if not snap.get("ok") or snap.get("page_id") != pid or entry is None:
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "目标页面上没有指定的选区。"}
            selected = entry.get("selection") or {}
            if tuple(selected.get("axes") or ()) != tuple(geometry(context)[0]):
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "选区与目标页面坐标轴不一致。"}
            bounds = selected.get("bounds")
            selection_id = sid
        try:
            values = _physical_limits(context, bounds)
        except (TypeError, ValueError, OverflowError) as exc:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc)}
        region = self._runtime.add_region(page_id=pid, initial_bounds=values, name=name, selection_id=selection_id)
        if region is None:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value,
                    "message": "当前页面不支持新增局部增强区域或已达上限。"}
        self._runtime._publish(
            EVENT_REGIONS_CHANGED,
            {"page_id": pid, "op": "create_from_selection", "region_id": region["region_id"]},
        )
        return {"ok": True, "page_id": pid, "region": _region_copy(context, region)}
