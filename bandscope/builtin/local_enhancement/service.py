# -*- coding: utf-8 -*-
"""``builtin.local_enhancement.service``：公开局部增强区域快照、锁定状态、批量更新回执与从选区显式创建接口。"""
from __future__ import annotations

import copy
import threading
from typing import Any, Dict, List, Mapping, Optional, Sequence

from bandscope.contracts.errors import ErrorCode, StalePluginInstanceError
from bandscope.core.local_enhancement import update_region_bounds

LOCAL_ENHANCEMENT_SERVICE = "builtin.local_enhancement.service"
EVENT_REGIONS_CHANGED = "builtin.local_enhancement.regions_changed"
CROP_SELECTION_SERVICE_ID = "builtin.crop_selection.service"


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
            page, _context, state = current
            pid = str(getattr(page, "page_id", "") or pid)
            for reg in state.get("regions") or ():
                if not isinstance(reg, Mapping):
                    continue
                item = copy.deepcopy(dict(reg))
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
            changed = bool(self._runtime.toggle_lock(bool(locked)))
            snap = self.get_regions_snapshot(page_id=page_id)
            self._runtime._publish(
                EVENT_REGIONS_CHANGED,
                {"page_id": snap.get("page_id"), "op": "lock_all", "locked": bool(locked)},
            )
            return {"ok": changed, "page_id": snap.get("page_id"), "locked": bool(locked)}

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
            if "name" in item and item["name"] is not None:
                reg["name"] = str(item["name"]).strip() or reg.get("name", rid)
                changed = True
            if "bounds" in item and item["bounds"] is not None:
                bounds = item["bounds"]
                try:
                    if isinstance(bounds, Mapping):
                        update_region_bounds(reg, dict(bounds), context)
                    elif isinstance(bounds, (list, tuple)) and len(bounds) in (4, 6):
                        bmap = {
                            "x": [float(bounds[0]), float(bounds[1])],
                            "y": [float(bounds[2]), float(bounds[3])],
                        }
                        if len(bounds) == 6:
                            bmap["e"] = [float(bounds[4]), float(bounds[5])]
                        reg["physical_bounds"] = copy.deepcopy(bmap)
                        reg["bounds"] = [float(v) for v in bounds]
                    changed = True
                except Exception as exc:
                    errors.append({"region_id": rid, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc)})
                    continue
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
        copied_bounds: Optional[List[float]] = None
        if bounds is not None:
            copied_bounds = [float(v) for v in bounds]
        else:
            crop_svc = None
            try:
                crop_svc = self._ctx.get_service(CROP_SELECTION_SERVICE_ID, required=False)
            except Exception:
                crop_svc = None
            if crop_svc is None:
                return {
                    "ok": False,
                    "code": ErrorCode.PLUGIN_PROVIDER_MISSING.value,
                    "message": "选区服务不可用，请显式传入 bounds。",
                }
            snap = crop_svc.get_selection_snapshot(page_id=page_id)
            if selection_id is not None:
                for entry in snap.get("entries") or ():
                    if entry.get("selection_id") == int(selection_id):
                        copied_bounds = crop_svc._extract_bounds_from_entry(entry)
                        break
            else:
                raw_b = snap.get("bounds")
                if raw_b is not None:
                    copied_bounds = [float(v) for v in raw_b]
            if not copied_bounds:
                return {
                    "ok": False,
                    "code": ErrorCode.INVALID_PARAMS.value,
                    "message": "当前页面没有可用的活动选区，无法从选区创建局部增强区域。",
                }

        region = self._runtime.add_region(page_id=page_id)
        if region is None:
            return {
                "ok": False,
                "code": ErrorCode.INVALID_PARAMS.value,
                "message": "当前页面不支持新增局部增强区域或已达上限。",
            }
        rid = str(region.get("region_id") or "")
        current = self._resolve_page_context_state(page_id, create=False)
        if current is not None:
            page, _context, state = current
            pid = str(getattr(page, "page_id", "") or "")
            for reg in state.get("regions") or ():
                if str(reg.get("region_id") or "") == rid:
                    reg["bounds"] = list(copied_bounds)
                    bmap: Dict[str, List[float]] = {
                        "x": [copied_bounds[0], copied_bounds[1]],
                        "y": [copied_bounds[2], copied_bounds[3]],
                    }
                    if len(copied_bounds) >= 6:
                        bmap["e"] = [copied_bounds[4], copied_bounds[5]]
                    reg["physical_bounds"] = bmap
                    reg["source_selection_id"] = selection_id
                    if name:
                        reg["name"] = str(name).strip()
                    region = copy.deepcopy(dict(reg))
                    break
            self._runtime.stats.invalidate(pid)
            self._runtime.notify_page_changed(page, state)
            self._runtime.sync_views_for_page(pid)
            self._runtime.sync_cards()
            self._runtime._publish(
                EVENT_REGIONS_CHANGED,
                {"page_id": pid, "op": "create_from_selection", "region_id": rid},
            )
        return {"ok": True, "page_id": page_id, "region": region}
