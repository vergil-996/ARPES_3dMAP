# -*- coding: utf-8 -*-
"""裁剪/框选插件的运行期管理器。

职责归属：
- 草稿（每页最多一个无编号裁剪框）与框选条目（按页独立编号池）分别由
  `CropController` / `SelectionBoxController` 持有，管理器只协调页面上下文；
- 每个视图的叠加层通过 `ICanvasService.acquire_overlay_layer` 获取（不显式传
  owner，归属由服务调用方上下文决定），工具停用时清理并释放；
- 所有协作只调用冻结契约方法，事件只发布到 `builtin.crop_selection.*` 命名空间。
"""
from __future__ import annotations

import logging
import math
import threading
import weakref
from dataclasses import dataclass, replace
from functools import wraps
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.canvas import (
    Box3D,
    EventAction,
    Handle2D,
    Handle3D,
    Line2D,
    OverlayStyle,
    PointerEvent2D,
    PointerEvent3D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.data import DataKind
from bandscope.core.box_drag_3d import (
    data_to_world_3d,
    ray_axis_parameter,
    ray_plane_intersection,
    world_to_data_3d,
)
from bandscope.ui import theme
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_SHELL,
    CORE_WORKSPACE,
)

from bandscope.builtin.crop_selection.geometry import (
    BOX_CLICK_SLOP_PX,
    handle_cursor,
    handle_layout,
    label_position,
    move_bounds,
    resize_bounds,
)
from bandscope.builtin.crop_selection.selection_geometry import remap_selection
from bandscope.builtin.crop_selection.service import EVENT_SELECTION_COMMITTED, EVENT_SELECTION_PREVIEW_CHANGED
from bandscope.builtin.crop_selection.model import (
    CROP_TOOL_ID,
    CURVE_CROP_PAGE_KINDS,
    CURVE_PAGE_KINDS,
    CURVE_VIEWS,
    CropActionResult,
    EVENT_APPLIED,
    EVENT_DRAFT_CHANGED,
    EVENT_ENTRIES_CHANGED,
    EVENT_SELECTION_CHANGED,
    EVENT_TOOL_ACTIVATED,
    EVENT_TOOL_DEACTIVATED,
    PATH_SLICE_PAGE_KIND,
    SELECTION_TOOL_ID,
    apply_selection,
    build_child_params,
    build_crop_context,
    build_path_crop_context,
    canonical_region_selection,
    capture_geometry,
    curve_crop_context,
    curve_plot_x,
    default_box_selection,
    default_crop_selection,
    selection_for,
)

_LOGGER = logging.getLogger("bandscope.crop_selection")

#: 叠加层内部 ID 前缀（按图层隔离，图层归属由画布服务绑定到本插件）。
_BOX_PREFIX = "crop_selection"
_CROP_BOX_ID = f"{_BOX_PREFIX}:crop:box"
_CROP_HANDLE_PREFIX = f"{_BOX_PREFIX}:crop:handle:"

_ACTIVE_STYLE = OverlayStyle(
    color=theme.ACCENT, alpha=1.0, line_width=2.0, fill=False, z_order=61, visible=True
)
_INACTIVE_STYLE = OverlayStyle(
    color=theme.ACCENT, alpha=1.0, line_width=2.0, fill=False, z_order=60, visible=True
)
_HANDLE_STYLE = OverlayStyle(
    color=theme.ACCENT, alpha=1.0, line_width=1.0, fill=True, z_order=63, visible=True
)
_LABEL_STYLE = OverlayStyle(
    color=theme.ACCENT, alpha=1.0, line_width=1.0, fill=False, z_order=64, visible=True
)


@dataclass
class _ViewToolState:
    view_id: str
    tool_id: str
    page: Any = None
    page_id: str = ""
    context: Optional[Dict[str, Any]] = None
    layer: Any = None


@dataclass
class _RememberedViewTool:
    """1.x 切焦记忆：视图失焦时记住其工具模式与浮窗状态，再聚焦回来时原样恢复。"""

    tool_id: str
    page_id: str = ""
    popup_visible: bool = False
    popup_position: Any = None


@dataclass
class _Gesture:
    tool_id: str
    selection_id: Optional[int]
    target_kind: str
    handle: str
    start_data: Tuple[float, ...]
    last_data: Tuple[float, ...]
    press_viewport: Tuple[float, float]
    start_selection: Any
    last_selection: Any
    revision: int = 0
    moved: bool = False
    handle_world: Optional[Tuple[float, float, float]] = None
    axis_press_s: Optional[float] = None
    plane_point: Optional[Tuple[float, float, float]] = None
    plane_normal: Optional[Tuple[float, float, float]] = None
    plane_press_world: Optional[Tuple[float, float, float]] = None


def _service_call(service: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    if service is None:
        return None
    method = getattr(service, name, None)
    if not callable(method):
        return None
    return method(*args, **kwargs)


def _selection_command(operation=None):
    """先解析页和视图，再对该页执行一次正式写入。草稿和查询只解析目标。"""
    def decorate(handler):
        @wraps(handler)
        def run(self, **kwargs):
            with self._selection_lock:
                page, view_id = self.resolve_target(kwargs.get("page_id"), kwargs.get("view_id"))
                if page is None or (
                    kwargs.get("source_id") is not None and kwargs["source_id"] != page.source_id
                ):
                    return {"ok": False, "code": "stale_target", "message": "目标页或视图不存在，或不再匹配。"}
                pid = page.page_id
                current = self.selection_revision(pid)
                # Agent 的页摘要由调度端校验后转为同一次读取的选区修订。
                # 外壳直调不能凭非空字符串宣称已校验，也允许传入从 list 读到的整数 revision。
                expected = kwargs.get("expected_revision")
                if expected is None:
                    expected = kwargs.get("revision")
                mismatch = expected is not None and (type(expected) is not int or expected != current)
                if mismatch or (operation and pid in self._writing):
                    return {"ok": False, "code": ErrorCode.REVISION_CONFLICT.value,
                            "message": "页面选区已改变或正在提交，请重新读取。", "page_id": pid,
                            "expected_revision": expected, "current_revision": current}
                if not operation:
                    return handler(self, page, view_id, **kwargs)
                kwargs["expected_revision"] = expected
                self._writing.add(pid)
                try:
                    result = handler(self, page, view_id, **kwargs)
                    if result.get("ok"):
                        result["revision"] = self._commit_revision(pid, operation, view_id)
                    return result
                finally:
                    self._writing.discard(pid)
        return run
    return decorate


class CropSelectionManager:
    """裁剪与框选工具共享的状态与交互协调器。"""

    def __init__(self, ctx: Any, plugin_id: str = "builtin.crop_selection") -> None:
        self.ctx = ctx
        self.plugin_id = str(plugin_id or "builtin.crop_selection")
        self.logger = getattr(ctx, "logger", None) or _LOGGER
        self._crop_controller = None
        self._selection_controller = None
        self._controllers_ready = False
        self._views: Dict[str, _ViewToolState] = {}
        self._remembered_views: Dict[str, _RememberedViewTool] = {}
        self._gestures: Dict[str, _Gesture] = {}
        self._buttons: Dict[str, List[Any]] = {}
        self._draft_selections = None
        # 创建序号只用于识别同名新框。正式修订覆盖增删、改名、几何与活动框。
        self._selection_lock = threading.RLock()
        self._revisions: Dict[str, int] = {}
        self._writing = set()
        self._disposed = False

    def selection_revision(self, page_id):
        return self._revisions.get(page_id, 0)

    def _commit_revision(self, page_id, operation, view_id=None):
        revision = self.selection_revision(page_id) + 1
        self._revisions[page_id] = revision
        store = self.selection_controller.page_selections
        self._publish(EVENT_SELECTION_COMMITTED, {
            "page_id": page_id, "view_id": view_id or None, "op": operation, "revision": revision,
            "active_id": store.active_id(page_id), "count": len(store.entries_for_page(page_id)),
        })
        return revision

    def _on_ui_commit(self, page_id, operation):
        with self._selection_lock:
            if self._disposed or not page_id or page_id in self._writing:
                return
            self._writing.add(page_id)
            try:
                self._commit_revision(page_id, operation, self._view_id_for_page(page_id))
            finally:
                self._writing.discard(page_id)

    def _draft_store(self):
        if self._draft_selections is None:
            from bandscope.core.page_selections import PageSelections

            self._draft_selections = PageSelections()
        return self._draft_selections

    # ------------------------------------------------------------------ 控制器
    def _ensure_controllers(self) -> None:
        if self._controllers_ready:
            return
        from bandscope.builtin.crop_selection.crop_controls import CropController
        from bandscope.builtin.crop_selection.selection_box_controls import (
            SelectionBoxController,
        )

        crop = CropController()
        selection = SelectionBoxController(prepare_edit=self._prepare_selection_edit)
        crop.selection_changed.connect(self._on_crop_selection_changed)
        crop.apply_requested.connect(self._on_crop_apply_requested)
        crop.popup.cancel_requested.connect(lambda: self.handle_escape(self._crop_view_id()))
        selection.selection_changed.connect(self._on_selection_changed)
        selection.entries_changed.connect(self._on_selection_entries_changed)
        selection.committed.connect(self._on_ui_commit)
        # 浮窗编辑直接写回控制器；路径页需在写回后重算 same-sample 逻辑锚。
        crop.popup.edited.connect(self._on_crop_popup_edited)
        self._crop_controller = crop
        self._selection_controller = selection
        self._controllers_ready = True

    @property
    def crop_controller(self):
        self._ensure_controllers()
        return self._crop_controller

    @property
    def selection_controller(self):
        self._ensure_controllers()
        return self._selection_controller

    # ------------------------------------------------------------------ 服务
    def _service(self, service_id: str) -> Any:
        try:
            return self.ctx.get_service(service_id, required=False)
        except Exception:
            return None

    def _publish(self, topic: str, payload: Mapping[str, Any]) -> None:
        if self._disposed:
            return
        try:
            self.ctx.publish(str(topic), dict(payload))
        except Exception:
            # 插件停用过程中信号可能滞后触发：发布失败不得影响清理。
            if not self._disposed:
                self.logger.debug("发布插件事件失败：%s", topic, exc_info=True)

    # ------------------------------------------------------------------ 视图与页面查询
    def resolve_target(self, page_id=None, view_id=None):
        """显式页可处于后台且未挂载。显式视图必须仍绑定请求页。"""
        if self._disposed:
            return None, None
        if view_id is not None:
            page = self._page_for_view(str(view_id)) if view_id else None
            if page_id is not None and getattr(page, "page_id", None) != page_id:
                return None, None
            return page, str(view_id)
        if page_id is None:
            active = self.active_view_id()
            if active:
                return self._page_for_view(active), active
            page = _service_call(self._service(CORE_WORKSPACE), "active_page")
        else:
            page = self._page_by_id(page_id) if page_id else None
        if page is None:
            return None, None
        vid = self._view_id_for_page(page.page_id)
        if vid and getattr(self._page_for_view(vid), "page_id", None) != page.page_id:
            vid = None
        return page, vid

    def active_view_id(self) -> Optional[str]:
        workspace = self._service(CORE_WORKSPACE)
        try:
            view = _service_call(workspace, "active_view")
        except Exception:
            return None
        if view is None:
            return None
        view_id = str(getattr(view, "view_id", "") or "")
        return view_id or None

    def _page_for_view(self, view_id: str) -> Any:
        workspace = self._service(CORE_WORKSPACE)
        if workspace is None:
            return None
        page_id: Optional[str] = None
        try:
            views = _service_call(workspace, "list_views") or ()
        except Exception:
            views = ()
        for view in views:
            if str(getattr(view, "view_id", "")) == str(view_id):
                raw = getattr(view, "page_id", None)
                page_id = str(raw) if raw is not None else None
                break
        if not page_id:
            return None
        try:
            return _service_call(workspace, "get_page", page_id)
        except Exception:
            return None

    def _page_by_id(self, page_id: Any) -> Any:
        if page_id is None:
            return None
        workspace = self._service(CORE_WORKSPACE)
        if workspace is None:
            return None
        try:
            return _service_call(workspace, "get_page", str(page_id))
        except Exception:
            return None

    def _capture_context_for_page(self, view_id: str, page: Any) -> Optional[Dict[str, Any]]:
        if page is None:
            return None
        if getattr(page, "page_kind", "") in CURVE_CROP_PAGE_KINDS:
            service = self._service("builtin.spectral_analysis.curve_pages")
            try:
                axes = _service_call(service, "read_curve_axes", page.page_id)
                context = curve_crop_context(axes) if isinstance(axes, Mapping) else None
            except Exception:
                self.logger.exception("读取曲线裁剪范围失败（view_id=%s）", view_id)
                return None
            if context is not None:
                self._set_curve_view_limits(context, view_id)
            return context
        data = self._service(CORE_DATA)
        canvas = self._service(CORE_CANVAS)
        snapshot = None
        if canvas is not None and view_id:
            capture = getattr(canvas, "capture_view_snapshot", None)
            if callable(capture):
                try:
                    snapshot = capture(view_id)
                except Exception:
                    snapshot = None
        from_canvas = snapshot is not None
        if snapshot is None:
            # 视图尚未挂载/尚未渲染时退回数据服务口径，保持无画布视图的空槽语义。
            try:
                snapshot = _service_call(
                    data,
                    "capture_view_data",
                    view_id=view_id or None,
                    page_id=str(getattr(page, "page_id", "") or ""),
                    scope="displayed_current",
                )
            except Exception:
                snapshot = None
        if snapshot is None:
            return None
        if str(getattr(page, "page_kind", "") or "") == PATH_SLICE_PAGE_KIND:
            try:
                return build_path_crop_context(snapshot)
            except Exception:
                self.logger.exception("构建路径页裁剪上下文失败（view_id=%s）", view_id)
                return None
        if from_canvas and getattr(snapshot, "kind", None) is DataKind.MAP_2D:
            array = np.asarray(getattr(snapshot, "array", ()))
            if array.ndim == 2:
                # 渲染面 2D 数组为 (ny, nx) 行主序；裁剪模型统一按 (x, y) 组织。
                snapshot = replace(snapshot, array=np.ascontiguousarray(array.T))
        full_axes = None
        source_id = getattr(page, "source_id", None)
        if source_id:
            try:
                full_axes = _service_call(data, "list_axes", str(source_id))
            except Exception:
                full_axes = None
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else None
        try:
            return build_crop_context(snapshot, page_params=params, full_axes=full_axes)
        except Exception:
            self.logger.exception("构建裁剪上下文失败（view_id=%s）", view_id)
            return None

    # ------------------------------------------------------------------ 路径切片页序号锚
    _PATH_SPATIAL_AXES = ("X", "Y", "E")

    @staticmethod
    def _is_path_slice_page(page: Any) -> bool:
        return page is not None and str(getattr(page, "page_kind", "") or "") == PATH_SLICE_PAGE_KIND

    @classmethod
    def _path_axis_grid_size(cls, context: Mapping[str, Any], axis: str) -> int:
        try:
            shape = tuple(int(size) for size in (context.get("full_shape") or ()))
        except (TypeError, ValueError):
            shape = ()
        if axis in cls._PATH_SPATIAL_AXES and len(shape) >= 3:
            return max(0, shape[cls._PATH_SPATIAL_AXES.index(axis)])
        coords = context.get("coords") or {}
        try:
            return int(np.asarray(coords.get(axis, ()), dtype=float).reshape(-1).size)
        except Exception:
            return 0

    def _log_path_bounds_clamp(self, page: Any, axes: Sequence[str], before: Any, after: Any) -> None:
        self.logger.warning(
            "路径页选区逻辑边界越界，已夹持到整页网格（page_id=%s, axes=%s, %s -> %s）",
            str(getattr(page, "page_id", "") or ""),
            tuple(axes),
            tuple(int(value) for value in before),
            tuple(int(value) for value in after),
        )

    @staticmethod
    def _same_path_context(left: Any, right: Any) -> bool:
        """判断两份路径页裁剪上下文是否表达同一显示窗（坐标、数据与掩膜）。"""
        if left is None or right is None:
            return left is right
        if not isinstance(left, Mapping) or not isinstance(right, Mapping):
            return False
        for key in (
            "view",
            "full_shape",
            "data_bounds",
            "plot_logical_bounds",
            "crop_empty",
            "e_flip",
            "rotation_angle",
            "slice_info",
            "plot_axes",
        ):
            if left.get(key) != right.get(key):
                return False
        try:
            left_data = np.asarray(left.get("data"), dtype=float)
            right_data = np.asarray(right.get("data"), dtype=float)
        except (TypeError, ValueError):
            return False
        if left_data.shape != right_data.shape or not np.array_equal(
            left_data, right_data, equal_nan=True
        ):
            return False
        left_coords = left.get("coords") or {}
        right_coords = right.get("coords") or {}
        if set(left_coords) != set(right_coords):
            return False
        for axis, values in left_coords.items():
            try:
                left_values = np.asarray(values, dtype=float).reshape(-1)
                right_values = np.asarray(right_coords.get(axis), dtype=float).reshape(-1)
            except (TypeError, ValueError):
                return False
            if left_values.shape != right_values.shape or not np.array_equal(
                left_values, right_values
            ):
                return False
        for key in ("spatial_valid_mask", "canvas_mask"):
            left_mask = left.get(key)
            right_mask = right.get(key)
            if (left_mask is None) != (right_mask is None):
                return False
            if left_mask is None:
                continue
            try:
                left_array = np.asarray(left_mask, dtype=bool)
                right_array = np.asarray(right_mask, dtype=bool)
            except (TypeError, ValueError):
                return False
            if left_array.shape != right_array.shape or not np.array_equal(
                left_array, right_array
            ):
                return False
        return True

    def _view_id_for_page(self, page_id: Any) -> Optional[str]:
        target = str(page_id or "")
        if not target:
            return None
        for state in self._views.values():
            if state.page_id == target:
                return state.view_id
        workspace = self._service(CORE_WORKSPACE)
        if workspace is None:
            return None
        try:
            for view in _service_call(workspace, "list_views") or ():
                if str(getattr(view, "page_id", "") or "") == target:
                    view_id = str(getattr(view, "view_id", "") or "")
                    if view_id:
                        return view_id
        except Exception:
            return None
        return None

    def _draft_store_has_page(self, page_id: Any) -> bool:
        store = self._draft_selections
        if store is None:
            return False
        try:
            return bool(store.entries_for_page(page_id))
        except Exception:
            return False

    def _update_path_crop_draft(self, page_id: str, updated: Any) -> None:
        crop = self.crop_controller
        if crop.page_id == page_id:
            crop.set_selection(updated, notify=False)
            return
        drafts = getattr(crop, "_drafts", None)
        if isinstance(drafts, dict):
            if updated is None:
                drafts.pop(page_id, None)
            else:
                drafts[page_id] = updated

    def _normalize_path_draft_store(
        self, page: Any, context: Optional[Mapping[str, Any]], page_id: str
    ) -> None:
        if context is None or not self._is_path_slice_page(page):
            return
        store = self._draft_selections
        if store is None:
            return
        for entry in list(store.entries_for_page(page_id)):
            if entry.selection is None:
                continue
            updated = self._normalize_path_state_selection(page, context, entry.selection)
            if updated is not None and updated != entry.selection:
                store.replace_selection(page_id, entry.selection_id, updated)

    def _normalize_path_page_containers(
        self, page: Any, context: Optional[Mapping[str, Any]], page_id: Any
    ) -> None:
        target = str(page_id or "")
        if context is None or not target or not self._is_path_slice_page(page):
            return
        crop = self.crop_controller
        draft = crop.selection_for_page(target)
        if draft is not None:
            updated = self._normalize_path_state_selection(page, context, draft)
            if updated is not None and updated != draft:
                self._update_path_crop_draft(target, updated)
        selection = self.selection_controller
        changed_ids = []
        for entry in list(selection.page_selections.entries_for_page(target)):
            if entry.selection is None:
                continue
            updated = self._normalize_path_state_selection(page, context, entry.selection)
            if updated is not None and updated != entry.selection:
                if selection.page_selections.replace_selection(
                    target, entry.selection_id, updated
                ):
                    changed_ids.append(int(entry.selection_id))
        if changed_ids:
            selection._refresh_after_geometry_change([target])
        self._normalize_path_draft_store(page, context, target)

    def _normalize_path_drafts_for_page(self, page_id: Any) -> None:
        target = str(page_id or "")
        if not target or not self._draft_store_has_page(target):
            return
        page = self._page_by_id(target)
        if not self._is_path_slice_page(page):
            return
        view_id = self._view_id_for_page(target)
        if not view_id:
            return
        context = self._capture_context_for_page(view_id, page)
        if context is not None:
            self._normalize_path_draft_store(page, context, target)

    def _sync_path_action_context(
        self,
        view_id: Optional[str],
        state: Optional[_ViewToolState],
        page: Any,
        context: Optional[Mapping[str, Any]],
        *,
        normalize: bool = True,
    ) -> None:
        if state is None or context is None or not self._is_path_slice_page(page):
            return
        page_id = str(getattr(page, "page_id", "") or "")
        page_changed = state.page_id != page_id
        if page_changed:
            state.page = page
            state.page_id = page_id
        if (
            not page_changed
            and state.context is not None
            and self._same_path_context(state.context, context)
        ):
            if normalize:
                self._normalize_path_state_selections(state)
            return
        state.context = context
        self._sync_controller_for_view(
            state, create_default=False, normalize=normalize
        )
        if view_id:
            self.refresh_overlay(view_id)

    def _derive_path_selection_from_logical(
        self, page: Any, context: Optional[Mapping[str, Any]], selection: Any
    ) -> Any:
        """按 logical_bounds（整页采样序号）与当前整页坐标重新推导物理边界。"""
        if selection is None or context is None:
            return None
        logical = getattr(selection, "logical_bounds", None)
        if logical is None:
            return None
        axes = tuple(str(axis) for axis in (getattr(selection, "axes", ()) or ()))
        if not axes or any(axis not in self._PATH_SPATIAL_AXES for axis in axes):
            return None
        if len(logical) != 2 * len(axes):
            return None
        coords = context.get("coords") or {}
        pairs = []
        changed = False
        for index, axis in enumerate(axes):
            size = self._path_axis_grid_size(context, axis)
            values = np.asarray(coords.get(axis, ()), dtype=float).reshape(-1)
            if size <= 0 or values.size != size:
                return None
            low = int(logical[2 * index])
            high = int(logical[2 * index + 1])
            low_c = min(max(0, low), size - 1)
            high_c = min(max(0, high), size - 1)
            if low_c > high_c:
                low_c, high_c = high_c, low_c
            if (low_c, high_c) != (low, high):
                changed = True
            pairs.append((axis, size, values, low_c, high_c))
        clamped = []
        bounds = []
        for axis, _size, values, low_c, high_c in pairs:
            clamped.extend((low_c, high_c))
            if low_c == high_c:
                center = float(values[low_c])
                if len(axes) == 2:
                    # 单采样逻辑锚合法：按 selection_for_context 的口径给物理边界 ±1e-6 padding。
                    bounds.extend((center - 1e-6, center + 1e-6))
                else:
                    bounds.extend((center, center))
            else:
                bounds.extend(sorted((float(values[low_c]), float(values[high_c]))))
        if changed:
            self._log_path_bounds_clamp(page, axes, logical, clamped)
        try:
            return replace(
                selection,
                bounds=tuple(bounds),
                logical_bounds=tuple(int(value) for value in clamped),
                rotation_angle=0.0,
            )
        except (TypeError, ValueError):
            return None

    def _capture_path_selection(
        self,
        page: Any,
        context: Optional[Mapping[str, Any]],
        selection: Any,
        *,
        recompute_logical: bool = False,
    ) -> Any:
        if selection is None or context is None or not self._is_path_slice_page(page):
            return selection
        view = str(getattr(selection, "view", "") or "")
        if view not in ("2d", "3d"):
            return selection
        source = selection
        if recompute_logical:
            try:
                source = replace(selection, logical_bounds=None)
            except (TypeError, ValueError):
                return selection
        if getattr(source, "logical_bounds", None) is not None:
            try:
                return replace(source, rotation_angle=0.0)
            except (TypeError, ValueError):
                return selection
        try:
            captured = capture_geometry(context, source, rotation_angle=0.0)
        except Exception:
            self.logger.warning(
                "路径页选区捕获逻辑边界失败（page_id=%s）",
                str(getattr(page, "page_id", "") or ""),
                exc_info=True,
            )
            return selection
        return captured if captured is not None else selection

    def _normalize_path_state_selection(
        self, page: Any, context: Optional[Mapping[str, Any]], selection: Any
    ) -> Any:
        if selection is None or context is None:
            return selection
        if getattr(selection, "logical_bounds", None) is not None:
            derived = self._derive_path_selection_from_logical(page, context, selection)
            return derived if derived is not None else selection
        return self._capture_path_selection(page, context, selection, recompute_logical=False)

    def _prepare_path_selection(
        self,
        page: Any,
        context: Optional[Mapping[str, Any]],
        selection: Any,
        *,
        explicit_edit: bool = False,
    ) -> Any:
        """动作/浮窗提交前处理。

        显式编辑（浮窗数值输入、手势拖拽）按新物理边界重算序号锚；动作路径读取已有选区时
        始终以 logical_bounds 为权威重推物理边界，不能拿旧物理值反向推断锚点。
        """
        if selection is None or context is None or not self._is_path_slice_page(page):
            return selection
        view = str(getattr(selection, "view", "") or "")
        if view not in ("2d", "3d"):
            return selection
        if getattr(selection, "logical_bounds", None) is None:
            return self._capture_path_selection(page, context, selection, recompute_logical=False)
        if explicit_edit:
            return self._capture_path_selection(page, context, selection, recompute_logical=True)
        derived = self._derive_path_selection_from_logical(page, context, selection)
        return derived if derived is not None else selection

    def _normalize_path_state_selections(
        self, state: _ViewToolState, *, context_changed: bool = True
    ) -> None:
        if state is None or state.context is None or not self._is_path_slice_page(state.page):
            return
        self._normalize_path_page_containers(state.page, state.context, state.page_id)

    # ------------------------------------------------------------------ 工具栏按钮同步
    def _is_tool_active_for_toolbar(self, tool_id: str) -> bool:
        """工具栏置黑/置白只反映当前聚焦视图的活动工具，不串用后台视图状态。"""
        active_view = self.active_view_id()
        if active_view:
            state = self._views.get(active_view)
            return bool(state is not None and state.tool_id == str(tool_id))
        return any(state.tool_id == str(tool_id) for state in self._views.values())

    def register_button(self, tool_id: str, button: Any) -> None:
        entries = self._buttons.setdefault(str(tool_id), [])
        entries.append(weakref.ref(button))
        self._set_button_checked(button, self._is_tool_active_for_toolbar(str(tool_id)))

    @staticmethod
    def _set_button_checked(button: Any, checked: bool) -> None:
        try:
            if bool(button.isChecked()) == bool(checked):
                return
            blocked = button.blockSignals(True)
            try:
                button.setChecked(bool(checked))
            finally:
                button.blockSignals(blocked)
        except RuntimeError:
            pass
        except Exception:
            pass

    def _sync_buttons(self, tool_id: Optional[str] = None) -> None:
        tool_ids = [str(tool_id)] if tool_id else list(self._buttons.keys())
        for tid in tool_ids:
            entries = self._buttons.get(tid, [])
            alive = []
            active = self._is_tool_active_for_toolbar(tid)
            for reference in entries:
                button = reference() if callable(reference) else None
                if button is None:
                    continue
                alive.append(reference)
                self._set_button_checked(button, active)
            self._buttons[tid] = alive

    def _first_button(self, tool_id: str) -> Any:
        for reference in list(self._buttons.get(str(tool_id), [])):
            button = reference() if callable(reference) else None
            if button is not None:
                return button
        return None

    def user_toggled_tool(
        self, kind: str, checked: bool, *, anchor_widget: Any = None
    ) -> bool:
        """工具栏开关：裁剪/框选严格互斥地激活或关闭活动视图上的工具。"""
        if self._disposed:
            return False
        tool_id = CROP_TOOL_ID if str(kind) == "crop" else SELECTION_TOOL_ID
        view_id = self.active_view_id()
        canvas = self._service(CORE_CANVAS)
        if not checked:
            if view_id is not None:
                self._remembered_views.pop(view_id, None)
            if view_id is not None and canvas is not None:
                state = self._views.get(view_id)
                if state is not None and state.tool_id == tool_id:
                    try:
                        canvas.deactivate_tool(view_id, reason="toolbar")
                    except Exception:
                        self.logger.debug("工具栏关闭工具失败", exc_info=True)
            self._sync_buttons()
            return False
        if view_id is None or canvas is None:
            self._sync_buttons()
            return False
        page = self._page_for_view(view_id)
        if not self._page_can_crop(page, tool_id):
            self._sync_buttons()
            return False
        self._remembered_views.pop(view_id, None)
        try:
            ok = bool(canvas.activate_tool(view_id, tool_id))
        except Exception:
            self.logger.exception("激活裁剪/框选工具失败")
            ok = False
        if not ok:
            self._sync_buttons()
            return False
        if str(kind) == "crop":
            state = self._views.get(view_id)
            if state is None:
                self._sync_buttons()
                return False
            # 用户主动重开时，已完全看不见的两条线重新放进当前视口。
            visible = (state.context or {}).get("initial_x_range")
            draft = self.crop_controller.selection
            if visible and draft is not None and not any(visible[0] <= x <= visible[1] for x in draft.bounds):
                self.crop_controller.set_selection(default_crop_selection(state.context))
            self.show_popup_for_view(view_id, anchor=anchor_widget)
        self._sync_buttons()
        return True

    # ------------------------------------------------------------------ 工具生命周期
    @staticmethod
    def _page_can_crop(page: Any, tool_id: str = CROP_TOOL_ID) -> bool:
        """曲线快照不要求体数据源，且只支持横轴裁剪。"""
        if page is None:
            return False
        kind = getattr(page, "page_kind", "")
        if kind in CURVE_PAGE_KINDS:
            return kind in CURVE_CROP_PAGE_KINDS and tool_id == CROP_TOOL_ID
        return bool(getattr(page, "source_id", None))

    def _set_curve_view_limits(self, context: Dict[str, Any], view_id: str) -> None:
        """竖线始终覆盖原始视口，首次开启时让两条边界落在当前缩放窗口内。"""
        try:
            snapshot = _service_call(self._service(CORE_CANVAS), "viewport_snapshot", view_id)
        except Exception:
            return
        limits = snapshot.get("limits") if isinstance(snapshot, Mapping) else None
        if not isinstance(limits, Mapping):
            return
        if limits.get("ylim"):
            extent = (*context["line_extent"], *limits["ylim"])
            context["line_extent"] = min(extent), max(extent)
        if limits.get("xlim"):
            left, right = sorted(curve_plot_x(context, x) for x in limits["xlim"])
            low, high = context["x_range"]
            if context["single_x"] and left < right:
                context["x_range"] = low, high = left, right
            visible = max(low, left), min(high, right)
            if visible[0] < visible[1]:
                context["initial_x_range"] = visible

    def handle_escape(self, view_id: Optional[str]) -> bool:
        state = self._views.get(view_id)
        if state is None or self._view_kind(state) not in CURVE_VIEWS:
            return False
        self._cancel_gesture(state.view_id, state)
        canvas = self._service(CORE_CANVAS)
        if canvas is None:
            return False
        canvas.deactivate_tool(state.view_id, reason="esc")
        return True

    def tool_activated(self, tool_id: str, view_id: str) -> None:
        if self._disposed:
            return
        tool_id = str(tool_id)
        view_id = str(view_id)
        if not view_id:
            return
        canvas = self._service(CORE_CANVAS)
        page = self._page_for_view(view_id)
        if not self._page_can_crop(page, tool_id):
            # 直接经画布激活也拒绝：立即退出工具，不登记状态、不建叠加层/草稿。
            if canvas is not None:
                try:
                    canvas.deactivate_tool(view_id, reason="unsupported_page")
                except Exception:
                    self.logger.debug("拒绝不支持页面的工具激活失败", exc_info=True)
            self._sync_buttons(tool_id)
            return
        # 严格互斥：同一时刻全窗口只允许一个裁剪/框选模式；另一工具在别的视图上也退出。
        for other_view, state in list(self._views.items()):
            if other_view == view_id and state.tool_id == tool_id:
                return
            if state.tool_id != tool_id and canvas is not None:
                try:
                    canvas.deactivate_tool(other_view, reason="preempted")
                except Exception:
                    self.logger.debug("抢占其他视图工具失败", exc_info=True)
        existing = self._views.pop(view_id, None)
        if existing is not None:
            self._release_layer(existing.layer)
        layer = None
        if canvas is not None:
            layer_id = (
                f"{self.plugin_id}.crop"
                if tool_id == CROP_TOOL_ID
                else f"{self.plugin_id}.selection"
            )
            try:
                # 不显式传 owner_plugin_id：归属由画布服务按调用方上下文绑定。
                layer = canvas.acquire_overlay_layer(view_id, layer_id, z_order=60)
            except Exception:
                self.logger.warning("获取叠加层失败（view_id=%s）", view_id, exc_info=True)
                layer = None
        page = self._page_for_view(view_id)
        context = self._capture_context_for_page(view_id, page)
        if context is None and getattr(page, "page_kind", "") in CURVE_CROP_PAGE_KINDS:
            self._release_layer(layer)
            self._toast("warning", "当前曲线没有可裁剪的数据。")
            if canvas is not None:
                canvas.deactivate_tool(view_id, reason="unsupported_page")
            self._sync_buttons()
            return
        state = _ViewToolState(
            view_id=view_id,
            tool_id=tool_id,
            page=page,
            page_id=str(getattr(page, "page_id", "") or ""),
            context=context,
            layer=layer,
        )
        self._remembered_views.pop(view_id, None)
        self._views[view_id] = state
        self._gestures.pop(view_id, None)
        self._deactivate_other_controller(tool_id)
        if page is not None and context is not None:
            # 打开工具时保证当前页有且仅有一个默认草稿/首个框选。
            self._sync_controller_for_view(state, create_default=True)
        self.refresh_overlay(view_id)
        self._sync_buttons()
        self._publish(
            EVENT_TOOL_ACTIVATED,
            {
                "view_id": view_id,
                "page_id": state.page_id,
                "tool_id": tool_id,
            },
        )

    def _capture_popup_memory(self, tool_id: str) -> Tuple[bool, Any]:
        if not self._controllers_ready:
            return False, None
        controller = (
            self._crop_controller
            if tool_id == CROP_TOOL_ID
            else self._selection_controller
        )
        popup = getattr(controller, "popup", None) if controller is not None else None
        if popup is None:
            return False, None
        try:
            visible = bool(
                popup.isVisible() or getattr(popup, "_desired_visible", False)
            )
            if not visible:
                return False, None
            from PyQt5.QtCore import QPoint

            return True, QPoint(popup.pos())
        except Exception:
            return False, None

    def tool_deactivated(self, tool_id: str, view_id: str, reason: str = "preempted") -> None:
        tool_id = str(tool_id)
        view_id = str(view_id)
        reason_text = str(reason or "")
        state = self._views.get(view_id)
        if state is not None and state.tool_id == tool_id:
            if reason_text == "view_unfocused":
                popup_visible, popup_position = self._capture_popup_memory(tool_id)
                self._remembered_views[view_id] = _RememberedViewTool(
                    tool_id=tool_id,
                    page_id=state.page_id,
                    popup_visible=popup_visible,
                    popup_position=popup_position,
                )
            else:
                self._remembered_views.pop(view_id, None)
            self._views.pop(view_id, None)
            self._gestures.pop(view_id, None)
            self._release_layer(state.layer)
        elif reason_text != "view_unfocused":
            self._remembered_views.pop(view_id, None)
        remaining = [item for item in self._views.values() if item.tool_id == tool_id]
        if not remaining:
            self._deactivate_controller_for(tool_id)
        else:
            self._sync_controller_for_view(remaining[-1], create_default=False)
        self._sync_buttons()
        self._publish(
            EVENT_TOOL_DEACTIVATED,
            {"view_id": view_id, "tool_id": tool_id, "reason": reason_text},
        )

    def _deactivate_controller_for(self, tool_id: str) -> None:
        if not self._controllers_ready:
            return
        if tool_id == CROP_TOOL_ID and self._crop_controller is not None:
            self._crop_controller.deactivate()
        elif tool_id == SELECTION_TOOL_ID and self._selection_controller is not None:
            self._selection_controller.deactivate()

    def _deactivate_other_controller(self, tool_id: str) -> None:
        if not self._controllers_ready:
            return
        if tool_id == CROP_TOOL_ID and self._selection_controller is not None:
            self._selection_controller.deactivate()
        elif tool_id == SELECTION_TOOL_ID and self._crop_controller is not None:
            self._crop_controller.deactivate()

    @staticmethod
    def _release_layer(layer: Any) -> None:
        if layer is None:
            return
        try:
            layer.clear()
        except Exception:
            pass
        try:
            layer.release()
        except Exception:
            pass

    # ------------------------------------------------------------------ 控制器同步
    def _sync_controller_for_view(
        self,
        state: _ViewToolState,
        *,
        create_default: bool = False,
        normalize: bool = True,
    ) -> None:
        if state is None or state.context is None or not state.page_id:
            return
        e_flip = bool(state.context.get("e_flip", False))
        context_changed = False
        if state.tool_id == CROP_TOOL_ID:
            crop = self.crop_controller
            context_changed = (
                crop.page_id != state.page_id or crop._context is not state.context
            )
            if context_changed:
                crop.activate(state.page_id, state.context, e_flip=e_flip)
            crop.enabled = True
            if create_default and crop.selection is None:
                crop.ensure_draft()
        elif state.tool_id == SELECTION_TOOL_ID:
            selection = self.selection_controller
            context_changed = (
                selection.page_id != state.page_id or selection._context is not state.context
            )
            if context_changed:
                selection.activate(state.page_id, state.context, e_flip=e_flip)
            selection.enabled = True
            if create_default and selection.page_id is not None and selection.active_selection_id is None:
                selection.add_selection()
        if normalize and self._is_path_slice_page(state.page):
            self._normalize_path_state_selections(state, context_changed=context_changed)

    def _refresh_state_page(self, state: _ViewToolState, page_id: str) -> bool:
        page = self._page_by_id(page_id)
        if page is None:
            state.page = None
            state.page_id = str(page_id)
            state.context = None
            self.refresh_overlay(state.view_id)
            return False
        context = self._capture_context_for_page(state.view_id, page)
        state.page = page
        state.page_id = str(page_id)
        state.context = context
        if context is None:
            self.refresh_overlay(state.view_id)
            return False
        # 页面切换后控制器按新页恢复已有状态；工具仍开启时补默认选区（不向其他页扩散）。
        self._sync_controller_for_view(state, create_default=True)
        self.refresh_overlay(state.view_id)
        return True

    # ------------------------------------------------------------------ 叠加层构建
    def refresh_overlay(self, view_id: str) -> None:
        state = self._views.get(str(view_id))
        if state is None or state.layer is None:
            return
        try:
            items = self._overlay_items(state)
        except Exception:
            self.logger.exception("构建裁剪/框选叠加层失败（view_id=%s）", view_id)
            items = []
        try:
            state.layer.set_items(items)
        except Exception:
            self.logger.warning("更新裁剪/框选叠加层失败（view_id=%s）", view_id, exc_info=True)

    def _refresh_overlays_for_tool(self, tool_id: str) -> None:
        for state in list(self._views.values()):
            if state.tool_id == tool_id:
                self.refresh_overlay(state.view_id)

    def _overlay_items(self, state: _ViewToolState) -> List[Any]:
        context = state.context
        if not context or not state.page_id:
            return []
        view = str(context.get("view", ""))
        if view in CURVE_VIEWS:
            draft = self._selection_for_state(state, None)
            if draft is None or state.tool_id != CROP_TOOL_ID:
                return []
            y0, y1 = context["line_extent"]
            xs = sorted(curve_plot_x(context, x) for x in draft.bounds)
            style = replace(_ACTIVE_STYLE, color="#3B82F6", line_style="dashed", line_width=1.6)
            return [
                Line2D(self._handle_id(None, side), (x, y0), (x, y1), style)
                for side, x in zip(("left", "right"), xs)
            ]
        if view not in ("3d", "2d"):
            return []
        boxes: List[Tuple[Optional[int], Any, str, bool]] = []
        if state.tool_id == CROP_TOOL_ID:
            if not self._controllers_ready:
                return []
            draft = self._crop_controller.selection_for_page(state.page_id)
            if draft is not None:
                boxes.append((None, draft, "", True))
        else:
            if not self._controllers_ready:
                return []
            page_selections = self._selection_controller.page_selections
            active_id = page_selections.active_id(state.page_id)
            gesture = self._gestures.get(state.view_id)
            if gesture is not None and gesture.revision == self.selection_revision(state.page_id):
                active_id = gesture.selection_id
            else:
                gesture = None
            for entry in page_selections.entries_for_page(state.page_id):
                if entry.selection is None:
                    continue
                preview = gesture is not None and entry.selection_id == gesture.selection_id
                boxes.append(
                    (
                        int(entry.selection_id),
                        gesture.last_selection if preview else entry.selection,
                        str(entry.label),
                        bool(entry.selection_id == active_id),
                    )
                )
        items: List[Any] = []
        for selection_id, selection, label, active in boxes:
            bounds = tuple(float(value) for value in selection.bounds)
            if view == "3d":
                x0, x1 = sorted((bounds[0], bounds[1]))
                y0, y1 = sorted((bounds[2], bounds[3]))
                e0, e1 = sorted((bounds[4], bounds[5]))
                style = replace(
                    _ACTIVE_STYLE if active else _INACTIVE_STYLE,
                    color=theme.ACCENT,
                    dim_volume=True,
                )
                box_id = self._box_id(selection_id)
                items.append(
                    Box3D(
                        box_id,
                        ((x0, x1), (y0, y1), (e0, e1)),
                        selectable_faces=True,
                        style=style,
                    )
                )
                # 3D 视图不绘制区域标记（Z1 等）：盒框只保留线框与手柄，标号仍在浮窗标题里。
                if active:
                    for name, xyz in handle_layout((x0, x1, y0, y1, e0, e1), "3d").items():
                        items.append(
                            Handle3D(
                                self._handle_id(selection_id, name),
                                xyz,
                                radius_px=12.0,
                                cursor=handle_cursor(name),
                                style=replace(_HANDLE_STYLE, color=theme.ACCENT, outline_color=theme.BG_2),
                            )
                        )
            else:
                x0, x1 = sorted((bounds[0], bounds[1]))
                y0, y1 = sorted((bounds[2], bounds[3]))
                style = replace(_ACTIVE_STYLE if active else _INACTIVE_STYLE, color=theme.ACCENT)
                box_id = self._box_id(selection_id)
                items.append(Rect2D(box_id, x0, y0, x1, y1, style=replace(style, outline_color=theme.BG_2)))
                if label:
                    items.append(
                        Text2D(
                            f"{_BOX_PREFIX}:selection:{selection_id}:label",
                            label_position((x0, x1, y0, y1), "2d"),
                            label,
                            style=replace(_LABEL_STYLE, color=theme.ACCENT, outline_color=theme.BG_2),
                        )
                    )
                if active:
                    for name, xy in handle_layout((x0, x1, y0, y1), "2d").items():
                        items.append(
                            Handle2D(
                                self._handle_id(selection_id, name),
                                xy,
                                hit_radius_px=10.0,
                                cursor=handle_cursor(name),
                                style=replace(
                                    _HANDLE_STYLE, color=theme.ACCENT, outline_color=theme.BG_2,
                                    square_handle=len(name) <= 2,
                                ),
                            )
                        )
        return items

    @staticmethod
    def _box_id(selection_id: Optional[int]) -> str:
        if selection_id is None:
            return _CROP_BOX_ID
        return f"{_BOX_PREFIX}:selection:{int(selection_id)}:box"

    @staticmethod
    def _handle_id(selection_id: Optional[int], name: str) -> str:
        if selection_id is None:
            return f"{_CROP_HANDLE_PREFIX}{name}"
        return f"{_BOX_PREFIX}:selection:{int(selection_id)}:handle:{name}"

    # ------------------------------------------------------------------ 工作区事件
    def on_workspace_page_deleted(self, payload: Mapping[str, Any]) -> None:
        """页面删除：清理该页的裁剪草稿、框选条目与仍指向该页的工具状态。"""
        if self._disposed or not isinstance(payload, Mapping):
            return
        page_id = str(payload.get("page_id") or "")
        if not page_id:
            return
        self._revisions.pop(page_id, None)
        if self._controllers_ready:
            try:
                self._crop_controller.remove_page(page_id)
            except Exception:
                pass
            try:
                self._selection_controller.remove_page(page_id)
            except Exception:
                pass
        if self._draft_selections is not None:
            try:
                self._draft_selections.clear_page(page_id)
            except Exception:
                pass
        for remembered_vid, entry in list(self._remembered_views.items()):
            if entry.page_id == page_id:
                self._remembered_views.pop(remembered_vid, None)
        for view_id, state in list(self._views.items()):
            if state.page_id == page_id:
                canvas = self._service(CORE_CANVAS)
                if canvas is not None:
                    try:
                        canvas.deactivate_tool(view_id, reason="page_switched")
                    except Exception:
                        pass
                if view_id in self._views:
                    self._views.pop(view_id, None)
                    self._gestures.pop(view_id, None)
                    self._release_layer(state.layer)
                    self._sync_buttons()

    def on_workspace_page_updated(self, payload: Mapping[str, Any]) -> None:
        """路径页重推序号锚，曲线页同步时间区间和横轴翻转。"""
        if self._disposed or not isinstance(payload, Mapping):
            return
        page_id = str(payload.get("page_id") or "").strip()
        if not page_id:
            return
        handled = False
        for view_id, state in list(self._views.items()):
            if state.page_id != page_id:
                continue
            if state.tool_id == SELECTION_TOOL_ID and self._gestures.pop(view_id, None) is not None:
                self.selection_controller.preview_id = None
                self.refresh_overlay(view_id)
            page = self._page_for_view(view_id) or self._page_by_id(page_id)
            if page is None or not (
                self._is_path_slice_page(page) or getattr(page, "page_kind", "") in CURVE_CROP_PAGE_KINDS
            ):
                continue
            context = self._capture_context_for_page(view_id, page)
            if context is None:
                if self._view_kind(state) in CURVE_VIEWS:
                    _service_call(self._service(CORE_CANVAS), "deactivate_tool", view_id, reason="no_data")
                continue
            state.page = page
            state.page_id = str(getattr(page, "page_id", "") or page_id)
            state.context = context
            self._sync_controller_for_view(state, create_default=context.get("view") in CURVE_VIEWS)
            self.refresh_overlay(view_id)
            handled = True
        if not handled:
            self._normalize_path_drafts_for_page(page_id)

    def on_workspace_view_closed(self, payload: Mapping[str, Any]) -> None:
        """视图关闭：清理该视图的失焦工具记忆。"""
        if self._disposed or not isinstance(payload, Mapping):
            return
        view_id = str(payload.get("view_id") or "")
        if view_id:
            self._remembered_views.pop(view_id, None)

    def on_workspace_focus_changed(self, payload: Mapping[str, Any]) -> None:
        """焦点切换：按 1.x 切焦记忆恢复该视图的工具模式、浮窗与工具栏按钮状态。"""
        if self._disposed or not isinstance(payload, Mapping):
            return
        view_id = str(payload.get("view_id") or "")
        page_id = str(payload.get("page_id") or "")
        state = self._views.get(view_id) if view_id else None
        if state is not None:
            if page_id and state.page_id and page_id != state.page_id:
                canvas = self._service(CORE_CANVAS)
                if canvas is not None:
                    try:
                        canvas.deactivate_tool(view_id, reason="page_switched")
                    except Exception:
                        pass
            elif state.context is not None:
                if self._is_path_slice_page(state.page):
                    page = self._page_for_view(view_id) or state.page
                    if page is not None:
                        fresh = self._capture_context_for_page(view_id, page)
                        if fresh is not None:
                            state.page = page
                            state.page_id = str(getattr(page, "page_id", "") or state.page_id)
                            state.context = fresh
                self._sync_controller_for_view(state)
                self.refresh_overlay(view_id)
            self._normalize_path_drafts_for_page(page_id or state.page_id)
            self._sync_buttons()
            return
        remembered = self._remembered_views.pop(view_id, None) if view_id else None
        if remembered is not None:
            page = self._page_for_view(view_id)
            current_page_id = str(getattr(page, "page_id", "") or page_id or "")
            if (
                page is not None
                and self._page_can_crop(page, remembered.tool_id)
                and (not remembered.page_id or current_page_id == remembered.page_id)
            ):
                canvas = self._service(CORE_CANVAS)
                if canvas is not None:
                    ok = False
                    try:
                        ok = bool(canvas.activate_tool(view_id, remembered.tool_id))
                    except Exception:
                        self.logger.debug("切焦恢复裁剪/框选工具失败", exc_info=True)
                    if ok and remembered.popup_visible:
                        if remembered.popup_position is not None:
                            self.show_popup_for_view(
                                view_id,
                                global_pos=remembered.popup_position,
                                clamp_to_view=False,
                            )
                        else:
                            self.show_popup_for_view(view_id)
        target_page_id = page_id
        if not target_page_id and view_id:
            page = self._page_for_view(view_id)
            target_page_id = str(getattr(page, "page_id", "") or "")
        self._normalize_path_drafts_for_page(target_page_id)
        self._sync_buttons()

    # ------------------------------------------------------------------ 信号回调
    def _on_crop_selection_changed(self) -> None:
        if self._disposed:
            return
        self._refresh_overlays_for_tool(CROP_TOOL_ID)
        controller = self._crop_controller
        selection = getattr(controller, "selection", None)
        page_id = getattr(controller, "page_id", None)
        self._publish(
            EVENT_DRAFT_CHANGED,
            {
                "page_id": page_id,
                "selection": selection.to_dict() if selection is not None else None,
            },
        )

    def _on_selection_changed(self) -> None:
        if self._disposed:
            return
        self._refresh_overlays_for_tool(SELECTION_TOOL_ID)
        controller = self._selection_controller
        selection = getattr(controller, "selection", None)
        page_id = getattr(controller, "page_id", None)
        active_id = getattr(controller, "active_selection_id", None)
        self._publish(
            EVENT_SELECTION_CHANGED,
            {
                "page_id": page_id,
                "active_id": active_id,
                "selection": selection.to_dict() if selection is not None else None,
            },
        )

    def _on_selection_entries_changed(self) -> None:
        if self._disposed:
            return
        self._refresh_overlays_for_tool(SELECTION_TOOL_ID)
        controller = self._selection_controller
        page_id = getattr(controller, "page_id", None)
        entries = []
        try:
            for entry in controller.entries_for_page(page_id):
                entries.append(
                    {
                        "selection_id": entry.selection_id,
                        "name": entry.name,
                        "label": entry.label,
                        "selection": entry.selection.to_dict()
                        if entry.selection is not None
                        else None,
                    }
                )
        except Exception:
            entries = []
        self._publish(EVENT_ENTRIES_CHANGED, {"page_id": page_id, "entries": entries})

    def _state_for_page_id(self, page_id: Any) -> Optional[_ViewToolState]:
        target = str(page_id or "")
        if not target:
            return None
        for state in self._views.values():
            if state.page_id == target:
                return state
        return None

    def _on_crop_popup_edited(self) -> None:
        if self._disposed or not self._controllers_ready:
            return
        crop = self._crop_controller
        state = self._state_for_page_id(getattr(crop, "page_id", None))
        if state is None or state.context is None or not self._is_path_slice_page(state.page):
            return
        page = self._page_for_view(state.view_id) or state.page
        fresh = self._capture_context_for_page(state.view_id, page)
        if fresh is not None and not self._same_path_context(state.context, fresh):
            state.page = page
            state.page_id = str(getattr(page, "page_id", "") or state.page_id)
            state.context = fresh
            # 只同步控制器上下文，不按旧锚归一化，避免覆盖浮窗刚写入的物理边界。
            self._sync_controller_for_view(state, create_default=False, normalize=False)
        draft = crop.selection_for_page(state.page_id)
        if draft is None:
            return
        prepared = self._prepare_path_selection(
            state.page, state.context, draft, explicit_edit=True
        )
        if prepared is not None and prepared != draft:
            # 控制器 commit_edits 已发过携带旧锚的变更；重算锚后必须再发一次一致状态。
            crop.set_selection(prepared, notify=True)
            self.refresh_overlay(state.view_id)

    def _prepare_selection_edit(self, page_id, selection):
        """在一次正式提交前计算路径锚点，避免先发布旧锚再更新一次。"""
        state = self._state_for_page_id(page_id)
        if state is None or state.context is None or not self._is_path_slice_page(state.page):
            return selection
        page = self._page_for_view(state.view_id)
        if page is None or page.page_id != page_id:
            return None
        fresh = self._capture_context_for_page(state.view_id, page)
        if fresh is not None and not self._same_path_context(state.context, fresh):
            state.page = page
            state.context = fresh
            self._sync_controller_for_view(state, create_default=False, normalize=False)
        return self._prepare_path_selection(page, state.context, selection, explicit_edit=True)

    def _on_crop_apply_requested(self, operation: str) -> None:
        if self._disposed:
            return
        view_id = self._crop_view_id()
        if view_id is None:
            return
        self.execute_crop(view_id, operation, source="popup")

    def _crop_view_id(self) -> Optional[str]:
        active = self.active_view_id()
        if active is not None and active in self._views:
            if self._views[active].tool_id == CROP_TOOL_ID:
                return active
        for view_id, state in self._views.items():
            if state.tool_id == CROP_TOOL_ID:
                return view_id
        return active

    # ------------------------------------------------------------------ 弹窗
    def _show_popup_at_release(self, state: _ViewToolState, event: Any) -> bool:
        """1.x 左键轻点：在抬起处呼出浮窗。

        指针事件契约只带视口坐标，插件拿不到视图的全局矩形（画布服务的非契约方法会被
        服务代理拒绝），所以用 Qt 的全局光标位置当作抬起处：真实鼠标输入时它就是抬起点。
        落点只按屏幕夹紧，不再夹进视图（1.x 会夹进视图）。
        """
        global_pos = None
        try:
            from PyQt5.QtGui import QCursor

            global_pos = QCursor.pos()
        except Exception:
            global_pos = None
        return self.show_popup_for_view(state.view_id, global_pos=global_pos)

    def show_popup_for_view(
        self,
        view_id: str,
        *,
        anchor: Any = None,
        global_pos: Any = None,
        clamp_to_view: bool = True,
    ) -> bool:
        """显示工具浮窗：给了 ``global_pos`` 就在该处呼出（1.x 左键轻点），否则贴工具按钮。"""
        state = self._views.get(str(view_id))
        if state is None or state.context is None:
            return False
        self._sync_controller_for_view(state)
        try:
            if state.tool_id == CROP_TOOL_ID:
                crop = self.crop_controller
                if crop.page_id != state.page_id or crop.selection_for_page(state.page_id) is None:
                    return False
                crop._sync_popup()
                popup = crop.popup
                tool_id = CROP_TOOL_ID
            else:
                selection = self.selection_controller
                if selection.page_id != state.page_id or selection.active_selection_id is None:
                    return False
                selection._sync_popup()
                popup = selection.popup
                tool_id = SELECTION_TOOL_ID
            from PyQt5.QtCore import QRect
            from PyQt5.QtWidgets import QWidget

            widget = anchor if anchor is not None else self._first_button(tool_id)
            view_rect = None
            if isinstance(widget, QWidget):
                toolbar = widget.window()
                target = getattr(toolbar, "target_widget", None)
                owner = toolbar.parentWidget() or toolbar
                if popup.parentWidget() is not owner:
                    popup.setParent(owner, popup.windowFlags())
                if isinstance(target, QWidget):
                    view_rect = QRect(target.mapToGlobal(target.rect().topLeft()), target.size())
            if global_pos is not None:
                popup.show_at(
                    global_pos,
                    view_key=state.view_id,
                    view_rect=view_rect if clamp_to_view else None,
                )
            else:
                popup.show_near(widget, view_key=state.view_id, view_rect=view_rect)
            return True
        except Exception:
            self.logger.debug("显示裁剪/框选浮窗失败", exc_info=True)
            return False

    # ------------------------------------------------------------------ 指针事件
    def handle_pointer(self, tool_id: str, event: Any) -> EventAction:
        if self._disposed:
            return EventAction.PASS_THROUGH
        view_id = str(getattr(event, "view_id", "") or "")
        state = self._views.get(view_id)
        if state is None or state.tool_id != str(tool_id):
            return EventAction.PASS_THROUGH
        phase = str(getattr(event, "phase", "") or "")
        if phase == "cancel":
            self._cancel_gesture(view_id, state)
            return EventAction.PASS_THROUGH
        if phase == "wheel" or phase == "double_click":
            return EventAction.PASS_THROUGH
        button = str(getattr(event, "button", "none") or "none")
        if button in ("right", "middle"):
            return EventAction.PASS_THROUGH
        event_page_id = str(getattr(event, "page_id", "") or "")
        if event_page_id and event_page_id != state.page_id:
            if getattr(self._page_for_view(view_id), "page_id", None) != event_page_id:
                return EventAction.PASS_THROUGH
            self._gestures.pop(view_id, None)
            if not self._refresh_state_page(state, event_page_id):
                return EventAction.PASS_THROUGH
        if state.context is None:
            return EventAction.PASS_THROUGH
        if not self._controllers_ready and phase == "press":
            # 无 Qt 环境下控制器尚未创建时无法维护草稿/条目，直接放行。
            return EventAction.PASS_THROUGH
        if view_id not in self._gestures:
            refreshed = False
            if phase == "press" and self._is_path_slice_page(state.page):
                page = self._page_for_view(view_id) or state.page
                if page is not None:
                    fresh = self._capture_context_for_page(view_id, page)
                    if fresh is not None and not self._same_path_context(
                        state.context, fresh
                    ):
                        # 定标后未收到 page_updated 时，手势也必须基于当前快照坐标捕获锚。
                        self._sync_path_action_context(
                            view_id, state, page, fresh, normalize=True
                        )
                        refreshed = True
            if not refreshed:
                self._sync_controller_for_view(state)
        if isinstance(event, PointerEvent3D):
            return self._handle_pointer_3d(state, event)
        return self._handle_pointer_2d(state, event)

    # ---- 2D 指针 ---------------------------------------------------------
    def _handle_pointer_2d(self, state: _ViewToolState, event: PointerEvent2D) -> EventAction:
        view_id = state.view_id
        phase = str(event.phase)
        if phase == "press":
            if str(event.button) != "left":
                return EventAction.PASS_THROUGH
            target = self._resolve_target_2d(state, event)
            if target is None:
                return EventAction.PASS_THROUGH
            selection_id, handle_name = target
            selection = self._selection_for_state(state, selection_id)
            if selection is None:
                return EventAction.PASS_THROUGH
            if getattr(event, "data_xy", None) is not None:
                data = tuple(float(v) for v in event.data_xy)
            elif selection.view in CURVE_VIEWS:
                return EventAction.PASS_THROUGH
            else:
                layout = handle_layout(selection.bounds, "2d")
                fallback = layout.get(handle_name) or layout.get("c")
                if fallback is None:
                    return EventAction.PASS_THROUGH
                data = tuple(float(v) for v in fallback)
            gesture = _Gesture(
                tool_id=state.tool_id,
                revision=self.selection_revision(state.page_id),
                selection_id=selection_id,
                target_kind=self._target_kind(state),
                handle=handle_name,
                start_data=data,
                last_data=data,
                press_viewport=(float(event.viewport_xy[0]), float(event.viewport_xy[1])),
                start_selection=selection,
                last_selection=selection,
            )
            self._gestures[view_id] = gesture
            if state.tool_id == SELECTION_TOOL_ID:
                self.selection_controller.preview_id = selection_id
                self.refresh_overlay(view_id)
            return EventAction.CONSUME
        if phase == "move":
            gesture = self._gestures.get(view_id)
            if gesture is None:
                return EventAction.PASS_THROUGH
            data = tuple(float(v) for v in event.data_xy) if event.data_xy is not None else gesture.last_data
            gesture.last_data = data
            gesture.moved = gesture.moved or self._moved_beyond_slop(gesture, event)
            self._apply_gesture_update(state, gesture, data)
            return EventAction.CONSUME
        if phase == "release":
            gesture = self._gestures.pop(view_id, None)
            if gesture is None:
                return EventAction.PASS_THROUGH
            if event.data_xy is not None:
                data = tuple(float(v) for v in event.data_xy)
                gesture.last_data = data
                self._apply_gesture_update(state, gesture, data)
            gesture.moved = gesture.moved or self._moved_beyond_slop(gesture, event)
            self._commit_gesture(state, gesture)
            if not gesture.moved:
                self._show_popup_at_release(state, event)
            return EventAction.CONSUME
        return EventAction.PASS_THROUGH

    def _resolve_target_2d(
        self, state: _ViewToolState, event: PointerEvent2D
    ) -> Optional[Tuple[Optional[int], str]]:
        hit_handle = getattr(event, "hit_handle_id", None)
        hit_overlay = getattr(event, "hit_overlay_id", None)
        parsed = self._parse_hit_ids(hit_overlay, hit_handle)
        if self._view_kind(state) in CURVE_VIEWS:
            # 两条线很近时选择离鼠标最近的一条，空白区域交给曲线画布平移。
            draft = self._selection_for_state(state, None)
            if draft is None or event.data_xy is None or not event.in_axes:
                return None
            xs = sorted(curve_plot_x(state.context, x) for x in draft.bounds)
            distances = [abs(x - event.data_xy[0]) for x in xs]
            if parsed in ((None, "left"), (None, "right")) or min(distances) <= abs(event.pixel_tolerance_data[0]) * 5:
                return None, "left" if distances[0] <= distances[1] else "right"
            return None
        if parsed is not None:
            return parsed
        # 测试/离屏面未预填命中信息时的本地退化命中判定。
        if getattr(event, "data_xy", None) is None:
            return None
        data = event.data_xy
        tolerance = getattr(event, "pixel_tolerance_data", (0.0, 0.0)) or (0.0, 0.0)
        tol_x = max(abs(float(tolerance[0])) * 16.0, 1e-12)
        tol_y = max(abs(float(tolerance[1])) * 16.0, 1e-12)
        candidates = self._selection_candidates(state)
        for selection_id, selection, active in reversed(candidates):
            if not active:
                continue
            for name, xy in handle_layout(selection.bounds, "2d").items():
                if abs(float(data[0]) - xy[0]) <= tol_x and abs(float(data[1]) - xy[1]) <= tol_y:
                    return selection_id, name
        for selection_id, selection, active in reversed(candidates):
            x0, x1 = sorted((float(selection.bounds[0]), float(selection.bounds[1])))
            y0, y1 = sorted((float(selection.bounds[2]), float(selection.bounds[3])))
            if (
                x0 - tol_x <= float(data[0]) <= x1 + tol_x
                and y0 - tol_y <= float(data[1]) <= y1 + tol_y
            ):
                return selection_id, "c"
        return None

    # ---- 3D 指针 ---------------------------------------------------------
    @staticmethod
    def _handle_axis_index(handle: str) -> Optional[int]:
        if len(handle) >= 2 and handle[0] in ("x", "y", "e") and handle[1] in ("0", "1"):
            return {"x": 0, "y": 1, "e": 2}[handle[0]]
        return None

    def _handle_pointer_3d(self, state: _ViewToolState, event: PointerEvent3D) -> EventAction:
        view_id = state.view_id
        phase = str(event.phase)
        if phase == "press":
            if str(event.button) != "left":
                return EventAction.PASS_THROUGH
            target = self._resolve_target_3d(state, event)
            if target is None:
                return EventAction.PASS_THROUGH
            selection_id, handle_name = target
            selection = self._selection_for_state(state, selection_id)
            if selection is None:
                return EventAction.PASS_THROUGH
            layout = handle_layout(selection.bounds, "3d")
            handle_data = layout.get(handle_name) or layout.get("c")
            coords = (state.context or {}).get("coords") or {}
            axes = tuple(getattr(selection, "axes", ("X", "Y", "E")) or ("X", "Y", "E"))
            ray = getattr(event, "ray", None)
            single_point_ray = (
                ray is not None
                and ray.entry_data is not None
                and ray.entry_data == ray.exit_data
            )
            current = self._pointer_data_3d(state.view_id, event) if single_point_ray else None
            if current is None:
                if handle_data is not None:
                    current = tuple(float(v) for v in handle_data)
                else:
                    current = self._pointer_data_3d(state.view_id, event)
            if current is None:
                return EventAction.PASS_THROUGH

            handle_world = None
            axis_press_s = None
            plane_point = None
            plane_normal = None
            plane_press_world = None
            if handle_data is not None and coords:
                handle_world = data_to_world_3d(coords, handle_data, axes)
            if handle_world is not None and ray is not None:
                axis_idx = self._handle_axis_index(handle_name)
                if axis_idx is not None:
                    axis_press_s = ray_axis_parameter(
                        ray.origin_world, ray.direction_world, handle_world, axis_idx
                    )
                else:
                    direction = np.asarray(ray.direction_world, dtype=np.float64)
                    norm = float(np.linalg.norm(direction))
                    if norm > 1e-15:
                        plane_normal = tuple(float(v) for v in (direction / norm))
                        plane_point = (
                            tuple(float(v) for v in event.hit_world_xyz)
                            if getattr(event, "hit_world_xyz", None) is not None
                            else handle_world
                        )
                        plane_press_world = ray_plane_intersection(
                            ray.origin_world, ray.direction_world, plane_point, plane_normal
                        )

            gesture = _Gesture(
                tool_id=state.tool_id,
                revision=self.selection_revision(state.page_id),
                selection_id=selection_id,
                target_kind=self._target_kind(state),
                handle=handle_name,
                start_data=current,
                last_data=current,
                press_viewport=(float(event.viewport_xy[0]), float(event.viewport_xy[1])),
                start_selection=selection,
                last_selection=selection,
                handle_world=handle_world,
                axis_press_s=axis_press_s,
                plane_point=plane_point,
                plane_normal=plane_normal,
                plane_press_world=plane_press_world,
            )
            self._gestures[view_id] = gesture
            if state.tool_id == SELECTION_TOOL_ID:
                self.selection_controller.preview_id = selection_id
                self.refresh_overlay(view_id)
            return EventAction.CONSUME
        if phase == "move":
            gesture = self._gestures.get(view_id)
            if gesture is None:
                return EventAction.PASS_THROUGH
            current = self._drag_data_3d(state, gesture, event)
            if current is not None:
                gesture.last_data = current
            gesture.moved = gesture.moved or self._moved_beyond_slop(gesture, event)
            self._apply_gesture_update(state, gesture, gesture.last_data)
            return EventAction.CONSUME
        if phase == "release":
            gesture = self._gestures.pop(view_id, None)
            if gesture is None:
                return EventAction.PASS_THROUGH
            current = self._drag_data_3d(state, gesture, event)
            if current is not None:
                gesture.last_data = current
                self._apply_gesture_update(state, gesture, current)
            gesture.moved = gesture.moved or self._moved_beyond_slop(gesture, event)
            self._commit_gesture(state, gesture)
            if not gesture.moved:
                self._show_popup_at_release(state, event)
            return EventAction.CONSUME
        return EventAction.PASS_THROUGH

    def _drag_data_3d(self, state, gesture, event):
        # 单点合成射线（离屏测试）直接返回精确数据点；真实 3D 相机射线沿面法轴或视平面无界拖动。
        ray = getattr(event, "ray", None)
        if ray is not None and ray.entry_data is not None and ray.entry_data == ray.exit_data:
            return self._pointer_data_3d(state.view_id, event)
        coords = (state.context or {}).get("coords") or {}
        axes = tuple(getattr(gesture.start_selection, "axes", ("X", "Y", "E")) or ("X", "Y", "E"))
        axis_idx = self._handle_axis_index(gesture.handle)
        if (
            axis_idx is not None
            and ray is not None
            and coords
            and gesture.handle_world is not None
            and gesture.axis_press_s is not None
        ):
            s_cur = ray_axis_parameter(
                ray.origin_world, ray.direction_world, gesture.handle_world, axis_idx
            )
            if s_cur is not None:
                new_world = list(gesture.handle_world)
                new_world[axis_idx] = float(new_world[axis_idx]) + (float(s_cur) - float(gesture.axis_press_s))
                mapped = world_to_data_3d(coords, new_world, axes)
                if mapped is not None:
                    return mapped
        if (
            gesture.handle == "c"
            and ray is not None
            and coords
            and gesture.handle_world is not None
            and gesture.plane_point is not None
            and gesture.plane_normal is not None
            and gesture.plane_press_world is not None
        ):
            cur_world = ray_plane_intersection(
                ray.origin_world, ray.direction_world, gesture.plane_point, gesture.plane_normal
            )
            if cur_world is not None:
                shifted_world = tuple(
                    float(gesture.handle_world[i])
                    + (float(cur_world[i]) - float(gesture.plane_press_world[i]))
                    for i in range(3)
                )
                mapped = world_to_data_3d(coords, shifted_world, axes)
                if mapped is not None:
                    return mapped
        if gesture.handle == "c":
            return self._pointer_data_3d(state.view_id, event)
        bounds = gesture.start_selection.bounds
        layout = handle_layout(bounds, "3d")
        start = layout[gesture.handle]
        opposite = layout[gesture.handle[0] + ("0" if gesture.handle[1] == "1" else "1")]
        canvas = self._service(CORE_CANVAS)
        endpoints = []
        for point in (start, opposite):
            world = canvas.map_3d_data_to_world(state.view_id, point) if canvas is not None else None
            if world is None and coords:
                world = data_to_world_3d(coords, point, axes)
            display = (
                canvas.map_3d_world_to_display(state.view_id, world)
                if canvas is not None and world is not None
                else None
            )
            if display is None:
                return self._pointer_data_3d(state.view_id, event)
            endpoints.append(np.asarray(display))
        direction = endpoints[1] - endpoints[0]
        length_squared = float(direction @ direction)
        if length_squared < 1.0:
            return start
        motion = np.asarray(event.viewport_xy) - gesture.press_viewport
        fraction = float(motion @ direction) / length_squared
        return tuple(a + fraction * (b - a) for a, b in zip(start, opposite))

    def _resolve_target_3d(
        self, state: _ViewToolState, event: PointerEvent3D
    ) -> Optional[Tuple[Optional[int], str]]:
        hit_handle = getattr(event, "hit_handle_id", None)
        hit_overlay = getattr(event, "hit_overlay_id", None)
        parsed = self._parse_hit_ids(hit_overlay, hit_handle)
        if parsed is not None:
            return parsed
        # 未预填命中信息时按可视投影近似判断手柄/盒体（含无界外推与最近手柄择优）。
        canvas = self._service(CORE_CANVAS)
        viewport = getattr(event, "viewport_xy", None)
        candidates = self._selection_candidates(state)
        coords = (state.context or {}).get("coords") or {}
        if canvas is not None and viewport is not None:
            best_handle = None
            for selection_id, selection, active in reversed(candidates):
                if not active:
                    continue
                axes = tuple(getattr(selection, "axes", ("X", "Y", "E")) or ("X", "Y", "E"))
                for name, xyz in handle_layout(selection.bounds, "3d").items():
                    try:
                        world = canvas.map_3d_data_to_world(state.view_id, xyz)
                        if world is None and coords:
                            world = data_to_world_3d(coords, xyz, axes)
                        display = (
                            canvas.map_3d_world_to_display(state.view_id, world)
                            if world is not None
                            else None
                        )
                    except Exception:
                        display = None
                    if display is None:
                        continue
                    dist = math.hypot(display[0] - viewport[0], display[1] - viewport[1])
                    if dist <= 12.0 and (best_handle is None or dist < best_handle[0]):
                        best_handle = (dist, selection_id, name)
            if best_handle is not None:
                return best_handle[1], best_handle[2]
        data_xyz = self._ray_entry_data(event)
        if data_xyz is not None:
            for selection_id, selection, _active in reversed(candidates):
                b = selection.bounds
                if (
                    min(b[0], b[1]) <= data_xyz[0] <= max(b[0], b[1])
                    and min(b[2], b[3]) <= data_xyz[1] <= max(b[2], b[3])
                    and min(b[4], b[5]) <= data_xyz[2] <= max(b[4], b[5])
                ):
                    return selection_id, "c"
        return None

    @staticmethod
    def _ray_entry_data(event: PointerEvent3D) -> Optional[Tuple[float, float, float]]:
        ray = getattr(event, "ray", None)
        if ray is None:
            return None
        entry = getattr(ray, "entry_data", None)
        if entry is None:
            return None
        try:
            values = tuple(float(v) for v in entry)
        except (TypeError, ValueError):
            return None
        if len(values) != 3 or not all(math.isfinite(v) for v in values):
            return None
        return values  # type: ignore[return-value]

    def _pointer_data_3d(self, view_id: str, event: PointerEvent3D) -> Optional[Tuple[float, ...]]:
        entry = self._ray_entry_data(event)
        if entry is not None:
            return entry
        hit_world = getattr(event, "hit_world_xyz", None)
        canvas = self._service(CORE_CANVAS)
        if hit_world is not None and canvas is not None:
            try:
                mapped = canvas.map_3d_world_to_data(view_id, tuple(hit_world))
            except Exception:
                mapped = None
            if mapped is not None:
                try:
                    values = tuple(float(v) for v in mapped)
                except (TypeError, ValueError):
                    values = ()
                if len(values) == 3 and all(math.isfinite(v) for v in values):
                    return values
        return None

    # ---- 命中 ID 解析与候选列表 -------------------------------------------
    @staticmethod
    def _parse_hit_ids(
        hit_overlay: Optional[str], hit_handle: Optional[str]
    ) -> Optional[Tuple[Optional[int], str]]:
        for raw, from_handle in ((hit_handle, True), (hit_overlay, False)):
            if not raw:
                continue
            text = str(raw)
            if text.startswith(_CROP_HANDLE_PREFIX):
                return None, text[len(_CROP_HANDLE_PREFIX):]
            if from_handle and text.startswith(f"{_BOX_PREFIX}:crop:"):
                suffix = text.rsplit(":", 1)[-1]
                return None, suffix
            if text == _CROP_BOX_ID:
                return None, "c"
            if text.startswith(f"{_BOX_PREFIX}:selection:"):
                rest = text[len(f"{_BOX_PREFIX}:selection:"):]
                parts = rest.split(":")
                if len(parts) >= 2:
                    try:
                        selection_id = int(parts[0])
                    except ValueError:
                        continue
                    if parts[1] == "box":
                        return selection_id, "c"
                    if parts[1] == "handle" and len(parts) >= 3:
                        return selection_id, parts[2]
                    if parts[1] == "label":
                        return selection_id, "c"
            if from_handle:
                # 某些测试替身直接把盒框 ID 放进 hit_handle_id。
                if text == _CROP_BOX_ID:
                    return None, "c"
        return None

    def _selection_candidates(
        self, state: _ViewToolState
    ) -> List[Tuple[Optional[int], Any, bool]]:
        result: List[Tuple[Optional[int], Any, bool]] = []
        if not self._controllers_ready or not state.page_id:
            return result
        if state.tool_id == CROP_TOOL_ID:
            draft = self._crop_controller.selection_for_page(state.page_id)
            if draft is not None:
                result.append((None, draft, True))
            return result
        page_selections = self._selection_controller.page_selections
        active_id = page_selections.active_id(state.page_id)
        for entry in page_selections.entries_for_page(state.page_id):
            if entry.selection is None:
                continue
            result.append((int(entry.selection_id), entry.selection, entry.selection_id == active_id))
        return result

    def _selection_for_state(
        self, state: _ViewToolState, selection_id: Optional[int]
    ) -> Any:
        if not self._controllers_ready or not state.page_id:
            return None
        if state.tool_id == CROP_TOOL_ID or selection_id is None:
            return self._crop_controller.selection_for_page(state.page_id)
        page_selections = self._selection_controller.page_selections
        target_id = selection_id
        if target_id is None:
            target_id = page_selections.active_id(state.page_id)
        entry = page_selections.entry(state.page_id, target_id)
        return entry.selection if entry is not None else None

    def _activate_selection_id(self, state: _ViewToolState, selection_id: Optional[int]) -> None:
        if state.tool_id != SELECTION_TOOL_ID or selection_id is None:
            return
        controller = self.selection_controller
        if controller.page_id != state.page_id:
            self._sync_controller_for_view(state)
        if controller.active_selection_id != selection_id:
            controller.activate_selection(selection_id, notify=True)

    def _target_kind(self, state: _ViewToolState) -> str:
        return "crop" if state.tool_id == CROP_TOOL_ID else "selection"

    @staticmethod
    def _moved_beyond_slop(gesture: _Gesture, event: Any) -> bool:
        viewport = getattr(event, "viewport_xy", None)
        if viewport is None:
            return False
        try:
            dx = float(viewport[0]) - float(gesture.press_viewport[0])
            dy = float(viewport[1]) - float(gesture.press_viewport[1])
        except (TypeError, ValueError):
            return False
        return math.hypot(dx, dy) > BOX_CLICK_SLOP_PX

    # ---- 手势更新与提交 ---------------------------------------------------
    def _view_kind(self, state: _ViewToolState) -> str:
        return str((state.context or {}).get("view", "2d"))

    def _limits_for_state(self, state: _ViewToolState) -> Optional[List[Tuple[float, float]]]:
        context = state.context or {}
        if str(context.get("view", "")) != "2d":
            return None
        plot_axes = context.get("plot_axes") or {}
        coords = context.get("coords") or {}
        limits: List[Tuple[float, float]] = []
        for prefix in ("x", "y"):
            key = plot_axes.get(prefix + "_key")
            values = np.asarray(coords.get(key, ()), dtype=float).reshape(-1)
            if values.size:
                limits.append((float(np.min(values)), float(np.max(values))))
            else:
                limits.append(None)  # type: ignore[arg-type]
        return limits  # type: ignore[return-value]

    def _apply_gesture_update(self, state: _ViewToolState, gesture: _Gesture, data: Sequence[float]) -> None:
        view_kind = self._view_kind(state)
        if state.tool_id == SELECTION_TOOL_ID and gesture.revision != self.selection_revision(state.page_id):
            return
        selection = gesture.last_selection
        if selection is None:
            return
        base = gesture.start_selection
        try:
            if view_kind in CURVE_VIEWS:
                context = state.context
                side = int(gesture.handle == "right")
                delta = data[0] - gesture.start_data[0]
                if context.get("mirror_offset") is not None:
                    side = 1 - side
                    delta = -delta
                low, high = context["x_range"]
                x = base.bounds[side] + delta
                updated_bounds = list(base.bounds)
                updated_bounds[side] = max(low, min(high, x))
            elif gesture.handle == "c":
                if view_kind == "3d":
                    if len(data) < 3 or len(base.bounds) < 6:
                        return
                    delta = (
                        float(data[0]) - gesture.start_data[0],
                        float(data[1]) - gesture.start_data[1],
                        float(data[2]) - gesture.start_data[2],
                    )
                    updated_bounds = move_bounds(base.bounds, delta, "3d", limits=None)
                else:
                    if len(data) < 2 or len(base.bounds) < 4:
                        return
                    delta = (
                        float(data[0]) - gesture.start_data[0],
                        float(data[1]) - gesture.start_data[1],
                    )
                    updated_bounds = move_bounds(
                        base.bounds, delta, "2d", limits=self._limits_for_state(state)
                    )
            else:
                updated_bounds = resize_bounds(base.bounds, gesture.handle, data, view_kind)
                if updated_bounds is None:
                    return
            updated = replace(base, bounds=tuple(updated_bounds))
        except (ValueError, TypeError):
            # 零宽度/非法范围的手势中间态不写入，保留最后一次有效选区。
            return
        if updated == selection:
            return
        gesture.last_selection = updated
        if state.tool_id == SELECTION_TOOL_ID:
            # 预览只绘制在本视图上，不改正式 PageSelections，取消也不需要写回。
            self._publish(EVENT_SELECTION_PREVIEW_CHANGED, {
                "page_id": state.page_id, "view_id": state.view_id, "selection_id": gesture.selection_id,
                "bounds": list(updated.bounds), "revision": gesture.revision, "preview": True,
            })
            self.refresh_overlay(state.view_id)
            return
        changed = self._update_selection(
            state, gesture.selection_id, updated, notify=False, recompute_logical=True
        )
        if changed:
            self.refresh_overlay(state.view_id)

    def _update_selection(
        self,
        state: _ViewToolState,
        selection_id: Optional[int],
        selection: Any,
        *,
        notify: bool,
        recompute_logical: bool = False,
    ) -> bool:
        if not self._controllers_ready:
            return False
        if (
            recompute_logical
            and state.context is not None
            and self._is_path_slice_page(state.page)
        ):
            captured = self._capture_path_selection(
                state.page, state.context, selection, recompute_logical=True
            )
            if captured is not None:
                selection = captured
        if state.tool_id == CROP_TOOL_ID:
            controller = self.crop_controller
            if controller.page_id != state.page_id:
                self._sync_controller_for_view(state)
            controller.set_selection(selection, notify=notify)
            return True
        controller = self.selection_controller
        if controller.page_id != state.page_id:
            self._sync_controller_for_view(state)
        active_id = controller.active_selection_id
        target_id = selection_id if selection_id is not None else active_id
        if target_id is None:
            return False
        return bool(controller.update_selection(target_id, selection, notify=notify))

    def _commit_gesture(self, state: _ViewToolState, gesture: _Gesture) -> None:
        if state.tool_id == SELECTION_TOOL_ID:
            with self._selection_lock:
                self.selection_controller.preview_id = None
                if (gesture.revision != self.selection_revision(state.page_id)
                        or state.page_id in self._writing
                        or getattr(self._page_for_view(state.view_id), "page_id", None) != state.page_id):
                    self.refresh_overlay(state.view_id)
                    return
                controller = self.selection_controller
                if controller.page_id != state.page_id:
                    self._sync_controller_for_view(state)
                if gesture.last_selection != gesture.start_selection:
                    controller.activate_selection(gesture.selection_id, notify=False)
                    self._update_selection(state, gesture.selection_id, gesture.last_selection,
                                           notify=True, recompute_logical=True)
                else:
                    self._activate_selection_id(state, gesture.selection_id)
                self.refresh_overlay(state.view_id)
            return
        selection = self._selection_for_state(state, gesture.selection_id)
        if selection is None:
            return
        if selection != gesture.start_selection:
            self._update_selection(
                state, gesture.selection_id, selection, notify=True, recompute_logical=True
            )
        self.refresh_overlay(state.view_id)

    def _cancel_gesture(self, view_id: str, state: _ViewToolState) -> None:
        gesture = self._gestures.pop(view_id, None)
        if gesture is None:
            return
        if state.tool_id == SELECTION_TOOL_ID:
            self.selection_controller.preview_id = None
            self.refresh_overlay(view_id)
            return
        selection = self._selection_for_state(state, gesture.selection_id)
        if selection is not None and selection != gesture.start_selection:
            self._update_selection(state, gesture.selection_id, gesture.start_selection, notify=True)
        self.refresh_overlay(view_id)

    # ------------------------------------------------------------------ 裁剪 / 置空执行
    def _resolve_action(self, view_id: Optional[str]) -> Tuple[Optional[str], Optional[_ViewToolState], Any, Optional[Dict[str, Any]], Optional[str]]:
        view_id = str(view_id) if view_id else self.active_view_id()
        if not view_id:
            return None, None, None, None, None
        state = self._views.get(view_id)
        page = self._page_for_view(view_id)
        if page is None and state is not None:
            page = state.page
        if page is None:
            return view_id, state, None, None, "当前视图没有绑定页面。"
        # 应用时重新抓取当前显示快照：旋转角度/翻转/时间帧可能在工具开启期间变化。
        context = self._capture_context_for_page(view_id, page)
        if context is None and state is not None and getattr(page, "page_kind", "") not in CURVE_PAGE_KINDS:
            context = state.context
        if context is None:
            return view_id, state, page, None, "当前页面没有可用的显示数据。"
        if self._is_path_slice_page(page):
            if state is not None:
                self._sync_path_action_context(view_id, state, page, context)
                context = state.context or context
            else:
                page_id = str(getattr(page, "page_id", "") or "")
                self._normalize_path_page_containers(page, context, page_id)
        return view_id, state, page, context, None

    def execute_crop(
        self,
        view_id: Optional[str],
        operation: str = "crop",
        *,
        source: str = "",
        selection: Any = None,
        bounds: Any = None,
        full_axes: Any = None,
    ) -> CropActionResult:
        if self._disposed:
            return CropActionResult(False, ErrorCode.STALE_INSTANCE.value, "插件实例已停用。")
        operation_value = "erase" if str(operation) == "erase" else "crop"
        action_label = "置空" if operation_value == "erase" else "裁剪"
        resolved_view, state, page, context, error = self._resolve_action(view_id)
        if error is not None or page is None or context is None:
            message = error or "当前没有可裁剪的页面。"
            self._report_error(state, message)
            return CropActionResult(
                False,
                ErrorCode.NO_SOURCE_PAGE.value if page is None else ErrorCode.INVALID_PARAMS.value,
                message,
                operation=operation_value,
                source_page_id=str(getattr(page, "page_id", "") or "") or None,
            )
        page_id = str(getattr(page, "page_id", "") or "")
        if bounds is not None:
            # 命令参数只作用于本次提交，不能借用另一个视图的浮窗写草稿。
            try:
                if context.get("view") in CURVE_VIEWS:
                    if (full_axes or not isinstance(bounds, (list, tuple)) or len(bounds) != 2
                            or any(isinstance(v, bool) or not isinstance(v, (int, float)) for v in bounds)):
                        raise ValueError("曲线裁剪只接受横轴下限和上限。")
                    selection = replace(default_crop_selection(context), bounds=tuple(map(float, bounds)))
                else:
                    full = selection_for(context, e_flip=bool(context.get("e_flip")))
                    selection = self._positioned_box(full, bounds, full_axes=full_axes)
            except (ValueError, OverflowError, TypeError) as exc:
                return CropActionResult(
                    False, ErrorCode.INVALID_PARAMS.value, str(exc) or "裁剪边界无效。",
                    operation=operation_value, source_page_id=page_id,
                )
        if selection is None:
            selection = self._draft_selection_for(page_id, context)
        if selection is None:
            message = "当前没有可用的裁剪范围。"
            self._report_error(state, message)
            return CropActionResult(
                False, ErrorCode.INVALID_PARAMS.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        if selection.view in CURVE_VIEWS and (operation_value != "crop" or len(selection.bounds) != 2):
            message = "曲线页仅支持沿横轴裁剪。"
            self._report_error(state, message)
            return CropActionResult(
                False, ErrorCode.INVALID_PARAMS.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        if str(selection.view) != str(context.get("view", "")):
            message = "裁剪范围与当前视图不匹配。"
            self._report_error(state, message)
            return CropActionResult(
                False, ErrorCode.INVALID_PARAMS.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        if self._is_path_slice_page(page) and str(getattr(selection, "view", "")) in ("2d", "3d"):
            prepared = self._prepare_path_selection(page, context, selection)
            if prepared is not None:
                selection = prepared
        selection = replace(selection, operation=operation_value)
        rotation_angle = float(context.get("rotation_angle", 0.0) or 0.0)
        if self._is_path_slice_page(page):
            rotation_angle = 0.0
        try:
            if selection.view in ("3d", "2d"):
                captured = capture_geometry(context, selection, rotation_angle=rotation_angle)
                cropped = apply_selection(context, captured, rotation_angle=rotation_angle)
            else:
                captured = selection
                cropped = apply_selection(context, selection)
        except Exception as exc:
            message = str(exc) or "裁剪范围无效。"
            self._report_error(state, message)
            return CropActionResult(
                False, ErrorCode.INVALID_PARAMS.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        if cropped.get("crop_empty") and operation_value != "erase":
            message = "裁剪范围内没有有效数据。"
            self._report_error(state, message)
            return CropActionResult(
                False, ErrorCode.INVALID_PARAMS.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        region = captured
        if selection.view == "3d" and selection.e_flip:
            region = canonical_region_selection(context, captured)
        region = replace(region, operation=operation_value)
        provenance = getattr(page, "provenance", None)
        source_params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        try:
            params = build_child_params(source_params, region, source_page_id=page_id)
        except Exception as exc:
            message = str(exc) or "无法生成裁剪参数。"
            self._report_error(state, message)
            return CropActionResult(
                False, ErrorCode.INVALID_PARAMS.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        title = f"{action_label} - {str(getattr(page, 'title', '') or '')}".strip()
        # 执行成功：自动退出源视图的裁剪/框选模式，再创建并聚焦结果页。
        self._exit_tool_before_publish(state, resolved_view)
        workspace = self._service(CORE_WORKSPACE)
        if workspace is None:
            message = "工作区服务不可用。"
            return CropActionResult(
                False, ErrorCode.NOT_AUTHORIZED.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        try:
            receipt = workspace.create_page(
                page.page_kind,
                source_id=page.source_id,
                parent_page_id=page.page_id,
                params=params,
                title=title,
                open_view=True,
                activate=True,
            )
        except Exception as exc:
            message = str(exc) or "创建裁剪结果页失败。"
            return CropActionResult(
                False, ErrorCode.PLUGIN_PROVIDER_MISSING.value, message,
                operation=operation_value, source_page_id=page_id,
            )
        if receipt is None or not bool(getattr(receipt, "ok", False)):
            message = str(getattr(receipt, "message", "") or "创建裁剪结果页失败。")
            code = str(getattr(receipt, "code", "") or ErrorCode.INVALID_PARAMS.value)
            self._toast("error", message)
            return CropActionResult(
                False, code, message,
                operation=operation_value, source_page_id=page_id,
                page_id=getattr(receipt, "page_id", None),
                view_id=getattr(receipt, "view_id", None),
                params=params,
            )
        result = CropActionResult(
            ok=True,
            code=ErrorCode.OK.value,
            message="",
            operation=operation_value,
            source_page_id=page_id,
            page_id=str(getattr(receipt, "page_id", "") or ""),
            view_id=str(getattr(receipt, "view_id", "") or "") or None,
            focused=bool(getattr(receipt, "focused", False)),
            selection=region.to_dict(),
            rotation_angle=rotation_angle,
            params=params,
            cropped=cropped,
        )
        self._publish(
            EVENT_APPLIED,
            {
                "operation": operation_value,
                "source_page_id": page_id,
                "page_id": result.page_id,
                "view_id": result.view_id,
                "source_view_id": resolved_view,
                "focused": result.focused,
                "rotation_angle": rotation_angle,
                "selection": region.to_dict(),
                "source": str(source or ""),
            },
        )
        return result

    def _draft_selection_for(self, page_id: str, context: Mapping[str, Any]) -> Any:
        if self._controllers_ready:
            draft = self._crop_controller.selection_for_page(page_id)
            if draft is not None:
                return draft
        return default_crop_selection(context, e_flip=bool(context.get("e_flip", False)))

    def _report_error(self, state: Optional[_ViewToolState], message: str) -> None:
        if not self._controllers_ready:
            return
        try:
            crop = self._crop_controller
            if state is None or crop.page_id == state.page_id or crop.page_id is None:
                crop.popup.set_error(str(message))
        except Exception:
            pass
        self._toast("error", str(message))

    def _toast(self, level: str, message: str) -> None:
        shell = self._service(CORE_SHELL)
        if shell is None:
            return
        try:
            shell.show_toast(str(level), str(message))
        except Exception:
            pass

    def _exit_tool_before_publish(
        self, state: Optional[_ViewToolState], resolved_view: Optional[str]
    ) -> None:
        if state is None or resolved_view is None:
            return
        canvas = self._service(CORE_CANVAS)
        if canvas is not None:
            try:
                canvas.deactivate_tool(resolved_view, reason="page_switched")
            except Exception:
                self.logger.debug("裁剪后退出源视图工具失败", exc_info=True)
        if resolved_view in self._views:
            self.tool_deactivated(state.tool_id, resolved_view, "page_switched")

    # ------------------------------------------------------------------ 菜单与命令入口
    def menu_apply(self, operation: str) -> CropActionResult:
        return self.execute_crop(None, "erase" if operation == "erase" else "crop", source="menu")

    def menu_add_selection(self) -> Optional[int]:
        if self._disposed:
            return None
        view_id = self.active_view_id()
        if view_id is None:
            return None
        state = self._views.get(view_id)
        canvas = self._service(CORE_CANVAS)
        if state is None or state.tool_id != SELECTION_TOOL_ID:
            if canvas is None:
                return None
            try:
                if not bool(canvas.activate_tool(view_id, SELECTION_TOOL_ID)):
                    return None
            except Exception:
                return None
            state = self._views.get(view_id)
            if state is None:
                return None
            return self.selection_controller.active_selection_id
        self._sync_controller_for_view(state)
        selection_id = self.selection_controller.add_selection()
        if selection_id is not None:
            if self._is_path_slice_page(state.page):
                self._normalize_path_state_selections(state, context_changed=False)
            self.refresh_overlay(view_id)
        return selection_id

    def menu_remove_selection(self) -> bool:
        if self._disposed or not self._controllers_ready:
            return False
        view_id = self.active_view_id()
        if view_id is None:
            return False
        state = self._views.get(view_id)
        if state is None or state.tool_id != SELECTION_TOOL_ID:
            return False
        self._sync_controller_for_view(state)
        active_id = self.selection_controller.active_selection_id
        if active_id is None:
            return False
        removed = self.selection_controller.remove_selection(active_id)
        if removed:
            try:
                self.selection_controller.popup.hide()
            except Exception:
                pass
        return bool(removed)

    @_selection_command()
    def command_apply_crop(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        if not vid:
            return {"ok": False, "code": ErrorCode.VIEW_NOT_FOUND.value, "message": "裁剪需要目标页的视图。"}
        view_id = vid
        result = self.execute_crop(
            str(view_id) if view_id else None,
            "erase" if bool(kwargs.get("erase")) else "crop",
            source="command",
            bounds=kwargs.get("bounds"),
            full_axes=kwargs.get("full_axes"),
        )
        return result.to_dict()

    def command_apply_erase(self, **kwargs: Any) -> Dict[str, Any]:
        return self.command_apply_crop(**dict(kwargs, erase=True))

    @_selection_command()
    def command_list_selections(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        page_id = page.page_id
        view_id = vid
        entries: List[Dict[str, Any]] = []
        active_id = None
        creation_revision = 0
        if self._controllers_ready and page_id:
            page_selections = self._selection_controller.page_selections
            active_id = page_selections.active_id(page_id)
            creation_revision = int(page_selections.creation_revision(page_id))
            for entry in page_selections.entries_for_page(page_id):
                entries.append(
                    {
                        "selection_id": entry.selection_id,
                        "instance_uid": int(getattr(entry, "instance_uid", 0) or 0),
                        "name": entry.name,
                        "label": entry.label,
                        "selection": entry.selection.to_dict()
                        if entry.selection is not None
                        else None,
                    }
                )
        return {
            "ok": bool(page_id),
            "view_id": view_id or None,
            "page_id": page_id or None,
            "active_id": active_id,
            "creation_revision": creation_revision,
            "revision": self.selection_revision(page_id),
            "entries": entries,
        }

    # ------------------------------------------------------------------ 几何换算（定标 / 改轴）
    def _refresh_overlays_for_page_ids(self, page_ids: Sequence[Any]) -> None:
        target = {str(page_id) for page_id in page_ids or ()}
        for state in list(self._views.values()):
            if str(getattr(state, "page_id", "") or "") in target:
                self.refresh_overlay(state.view_id)

    def _draft_store_geometry_snapshot(self, page_ids: Sequence[Any]) -> Dict[Any, Dict[str, Any]]:
        snapshot: Dict[Any, Dict[str, Any]] = {}
        store = self._draft_selections
        if store is None:
            return snapshot
        for page_id in page_ids or ():
            snapshot[page_id] = {
                "entries": [
                    (int(entry.selection_id), str(entry.name), entry.selection)
                    for entry in store.entries_for_page(page_id)
                ],
                "active_id": store.active_id(page_id),
            }
        return snapshot

    def _clear_draft_store_pages(self, page_ids: Sequence[Any]) -> int:
        store = self._draft_selections
        if store is None:
            return 0
        cleared = 0
        for page_id in page_ids or ():
            count = len(store.entries_for_page(page_id))
            if count or store.active_id(page_id) is not None:
                store.clear_page(page_id)
                cleared += count
        return cleared

    def _restore_draft_store_geometry(self, snapshot: Any) -> None:
        if not isinstance(snapshot, Mapping):
            return
        store = self._draft_store()
        for page_id, state in snapshot.items():
            if page_id is None or not isinstance(state, Mapping):
                continue
            entries = list(state.get("entries") or ())
            store.restore_entries(page_id, entries, state.get("active_id"))

    def remap_page_geometry(
        self,
        page_ids: Any,
        old_coords: Any = None,
        new_coords: Any = None,
        *,
        clear: bool = False,
        on_error_clear: bool = False,
    ) -> Dict[str, Any]:
        """把指定页面的框选条目与裁剪草稿换算到新坐标；clear 清空。"""
        return self._commit_geometry(page_ids, "remap", lambda pages: self._remap_geometry(
            pages, old_coords, new_coords, clear=clear, on_error_clear=on_error_clear,
        ))

    def _commit_geometry(self, page_ids, operation, apply):
        # 同一个页面可能通过多个视图出现在调用方列表中。必须先去重和逐页核对再整体换算。
        if self._disposed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        if isinstance(page_ids, (str, bytes)):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "请提供页面编号列表。"}
        page_ids = tuple(page_ids or ())
        if any(not isinstance(pid, str) or not pid for pid in page_ids):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "页面编号无效。"}
        pages = list(dict.fromkeys(page_ids))
        with self._selection_lock:
            if any(not pid or self._page_by_id(pid) is None for pid in pages):
                return {"ok": False, "code": "stale_target", "message": "目标页面已不存在。"}
            if self._writing.intersection(pages):
                return {"ok": False, "code": ErrorCode.REVISION_CONFLICT.value, "message": "选区正在提交。"}
            self._writing.update(pages)
            try:
                result = apply(pages)
                if result.get("ok"):
                    result["revisions"] = {
                        pid: self._commit_revision(pid, operation, self._view_id_for_page(pid)) for pid in pages
                    }
                    if isinstance(result.get("snapshot"), dict):
                        result["snapshot"]["post_revisions"] = dict(result["revisions"])
                return result
            finally:
                self._writing.difference_update(pages)

    def _remap_geometry(self, pages, old_coords, new_coords, *, clear, on_error_clear):
        if not pages:
            return {"ok": True, "remapped": 0, "cleared": 0, "snapshot": None}
        self._ensure_controllers()
        crop = self._crop_controller
        selection = self._selection_controller
        old_map = dict(old_coords) if isinstance(old_coords, Mapping) else {}
        new_map = dict(new_coords) if isinstance(new_coords, Mapping) else {}

        def mapper(item: Any) -> Any:
            return remap_selection(item, old_map, new_map)

        # 路径页以整页采样序号为锚，来源坐标定标不改变锚点：跳过来源坐标换算；
        # 但 clear=True（改轴等无法换算的场景）必须清掉路径页内存草稿、条目与临时草稿。
        path_set = {
            page_id
            for page_id in pages
            if self._is_path_slice_page(self._page_by_id(page_id))
        }
        target_pages = [page_id for page_id in pages if page_id not in path_set]
        path_pages = [page_id for page_id in pages if page_id in path_set]
        draft_snapshot = crop.geometry_snapshot(pages)
        selection_snapshot = selection.geometry_snapshot(pages)
        draft_store_snapshot = self._draft_store_geometry_snapshot(pages)
        snapshot = {
            "draft": draft_snapshot,
            "selection": selection_snapshot,
            "draft_store": draft_store_snapshot,
        }
        try:
            draft_result = crop.remap_drafts(target_pages, mapper, clear=bool(clear))
            selection_result = selection.remap_page_selections(
                target_pages, mapper, clear=bool(clear)
            )
            # 临时框与正式框用同一组旧轴、新轴。路径页保留自身的采样锚。
            if clear:
                selection_result["cleared"] += self._clear_draft_store_pages(target_pages)
            elif self._draft_selections is not None:
                for pid in target_pages:
                    for entry in self._draft_selections.entries_for_page(pid):
                        mapped = mapper(entry.selection)
                        if mapped != entry.selection:
                            self._draft_selections.replace_selection(pid, entry.selection_id, mapped)
                            selection_result["remapped"] += 1
            path_cleared = 0
            if clear and path_pages:
                path_draft_result = crop.remap_drafts(path_pages, mapper, clear=True)
                path_selection_result = selection.remap_page_selections(
                    path_pages, mapper, clear=True
                )
                path_cleared = (
                    int(path_draft_result.get("cleared", 0))
                    + int(path_selection_result.get("cleared", 0))
                    + self._clear_draft_store_pages(path_pages)
                )
        except Exception as exc:
            if on_error_clear:
                try:
                    crop.remap_drafts(pages, None, clear=True)
                    selection.remap_page_selections(pages, None, clear=True)
                    self._clear_draft_store_pages(pages)
                except Exception:
                    crop.restore_drafts(draft_snapshot)
                    selection.restore_page_selections(selection_snapshot)
                    self._restore_draft_store_geometry(draft_store_snapshot)
                    return {
                        "ok": False,
                        "code": ErrorCode.INVALID_PARAMS.value,
                        "message": f"无法换算框选范围：{exc}",
                    }
                cleared = sum(
                    1 for value in draft_snapshot.values() if value is not None
                ) + sum(
                    len(state.get("entries") or ())
                    for state in selection_snapshot.values()
                    if isinstance(state, Mapping)
                ) + sum(
                    len(state.get("entries") or ())
                    for state in draft_store_snapshot.values()
                    if isinstance(state, Mapping)
                )
                self._refresh_overlays_for_page_ids(pages)
                return {
                    "ok": True,
                    "remapped": 0,
                    "cleared": cleared,
                    "snapshot": snapshot,
                    "cleared_on_error": True,
                }
            crop.restore_drafts(draft_snapshot)
            selection.restore_page_selections(selection_snapshot)
            self._restore_draft_store_geometry(draft_store_snapshot)
            self._refresh_overlays_for_page_ids(pages)
            return {
                "ok": False,
                "code": ErrorCode.INVALID_PARAMS.value,
                "message": f"无法换算框选范围：{exc}",
            }
        self._refresh_overlays_for_page_ids(pages)
        return {
            "ok": True,
            "remapped": int(draft_result.get("remapped", 0))
            + int(selection_result.get("remapped", 0)),
            "cleared": int(draft_result.get("cleared", 0))
            + int(selection_result.get("cleared", 0))
            + path_cleared,
            "snapshot": snapshot,
        }

    def restore_page_geometry(self, snapshot: Any) -> Dict[str, Any]:
        if self._disposed:
            return {"ok": False, "code": ErrorCode.STALE_INSTANCE.value, "message": "插件实例已停用。"}
        if not isinstance(snapshot, Mapping):
            return {"ok": True}
        draft_snapshot = snapshot.get("draft")
        selection_snapshot = snapshot.get("selection")
        draft_store_snapshot = snapshot.get("draft_store")
        draft_snapshot = dict(draft_snapshot) if isinstance(draft_snapshot, Mapping) else {}
        selection_snapshot = (
            dict(selection_snapshot) if isinstance(selection_snapshot, Mapping) else {}
        )
        draft_store_snapshot = (
            dict(draft_store_snapshot) if isinstance(draft_store_snapshot, Mapping) else {}
        )

        def restore(pages):
            expected = snapshot.get("post_revisions")
            if isinstance(expected, Mapping) and any(
                expected.get(pid) != self.selection_revision(pid) for pid in pages
            ):
                return {"ok": False, "code": ErrorCode.REVISION_CONFLICT.value,
                        "message": "换算后选区已有新提交，拒绝覆盖。"}
            self._ensure_controllers()
            self._crop_controller.restore_drafts(draft_snapshot)
            self._selection_controller.restore_page_selections(selection_snapshot)
            if draft_store_snapshot:
                self._restore_draft_store_geometry(draft_store_snapshot)
            self._refresh_overlays_for_page_ids(pages)
            return {"ok": True}

        page_ids = list(draft_snapshot) + list(selection_snapshot) + list(draft_store_snapshot)
        return self._commit_geometry(page_ids, "restore", restore)

    def command_remap_selections(self, **kwargs: Any) -> Dict[str, Any]:
        return self.remap_page_geometry(
            kwargs.get("page_ids") or (),
            kwargs.get("old_coords") or {},
            kwargs.get("new_coords") or {},
            clear=bool(kwargs.get("clear")),
            on_error_clear=bool(kwargs.get("on_error_clear")),
        )

    def command_restore_selections(self, **kwargs: Any) -> Dict[str, Any]:
        return self.restore_page_geometry(kwargs.get("snapshot"))

    @staticmethod
    def _positioned_box(full, bounds, *, full_axes=None):
        if (full is None or full.view in CURVE_VIEWS
                or len(getattr(full, "axes", ()) or ()) not in (2, 3)):
            raise ValueError("当前页面不支持框选。")
        if not isinstance(bounds, (tuple, list)) or any(
            isinstance(v, bool) or not isinstance(v, (float, int)) or not math.isfinite(float(v))
            for v in bounds
        ):
            raise ValueError("坐标必须是有限数值。")
        numeric = tuple(float(v) for v in bounds)
        expected_len = len(full.bounds)
        full_axis_set = {str(axis).strip().upper() for axis in (full_axes or ()) if str(axis).strip()}
        if len(full.axes) == 3:
            if len(numeric) == 6:
                resolved = numeric
            elif len(numeric) == 4 and "E" in full_axis_set and full.axes == ("X", "Y", "E"):
                resolved = numeric + tuple(float(v) for v in full.bounds[4:6])
            else:
                raise ValueError("三维选区须提供 6 个轴边界 [x0,x1,y0,y1,e0,e1]，或显式传 full_axes=['E'] 表示全 E 轴。")
        else:
            if len(numeric) != expected_len:
                raise ValueError(f"二维选区须提供 {expected_len} 个边界值。")
            resolved = numeric
        if full_axis_set:
            mutable = list(resolved)
            for idx, axis in enumerate(full.axes):
                if axis in full_axis_set:
                    mutable[idx * 2] = float(full.bounds[idx * 2])
                    mutable[idx * 2 + 1] = float(full.bounds[idx * 2 + 1])
            resolved = tuple(mutable)
        box = replace(full, bounds=resolved)
        for i in range(0, len(box.bounds), 2):
            low, high = box.bounds[i:i + 2]
            if low > high:
                raise ValueError("边界下限不能大于上限。")
            if low < full.bounds[i] or high > full.bounds[i + 1] or (i < 4 and low == high):
                raise ValueError("边界超出页面范围或空间宽度为零。")
        return box

    def _capture_boxes_for_page(self, view_id: Any, page_id: Any, boxes: Sequence[Any]) -> List[Any]:
        page = self._page_for_view(str(view_id)) if view_id else None
        if page is None or str(getattr(page, "page_id", "") or "") != str(page_id or ""):
            page = self._page_by_id(page_id)
        if not self._is_path_slice_page(page):
            return list(boxes)
        state = self._views.get(str(view_id)) if view_id else None
        state_matches = (
            state is not None
            and state.page_id == str(page_id)
            and state.context is not None
        )
        context = self._capture_context_for_page(str(view_id or ""), page)
        if context is None and state_matches:
            context = state.context
        if context is None:
            return list(boxes)
        if state_matches:
            self._sync_path_action_context(str(view_id), state, page, context)
            context = state.context or context
        else:
            target = str(getattr(page, "page_id", "") or page_id)
            self._normalize_path_page_containers(page, context, target)
        captured = []
        for box in boxes:
            if box is None:
                captured.append(box)
                continue
            prepared = self._prepare_path_selection(page, context, box)
            captured.append(prepared if prepared is not None else box)
        return captured

    def _commit_boxes(self, view_id, page_id, boxes, *, names=None):
        controller = self.selection_controller
        boxes = self._capture_boxes_for_page(view_id, page_id, list(boxes or ()))
        for entry in controller.page_selections.entries_for_page(page_id):
            if entry.selection is None or (entry.selection.view, entry.selection.axes) != (boxes[0].view, boxes[0].axes):
                return {"ok": False, "code": "stale_target", "message": "已有选区与目标轴不一致。"}
        try:
            # Publish before activation so the tool never creates a default box.
            with controller.page_selections.add_batch(page_id, boxes, names=names) as ids:
                if view_id and self.active_view_id() == view_id:
                    state = self._views.get(view_id)
                    if state is None or state.tool_id != SELECTION_TOOL_ID:
                        if not self._service(CORE_CANVAS).activate_tool(view_id, SELECTION_TOOL_ID):
                            raise RuntimeError("框选工具未激活")
                    state = self._views.get(view_id)
                    if state is None or state.page_id != page_id:
                        raise RuntimeError("目标页面已切换")
                    self._sync_controller_for_view(state)
                controller._refresh_after_geometry_change([page_id])
                self._refresh_overlays_for_page_ids([page_id])
                if self.resolve_target(page_id, view_id)[0] is None:
                    raise RuntimeError("目标页面已切换")
        except Exception:
            self.logger.warning("批量框选失败", exc_info=True)
            controller._refresh_after_geometry_change([page_id])
            self._refresh_overlays_for_page_ids([page_id])
            return {"ok": False, "code": "action_failed", "message": "批量框选失败，请核对当前页面和选区。"}
        return {
            "ok": True,
            "page_id": page_id,
            "view_id": view_id,
            "selection_id": ids[-1] if ids else None,
            "selection_ids": ids,
            "bounds": [list(box.bounds) for box in boxes],
        }

    @_selection_command("add")
    def command_add_selection(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        view_id = vid
        full_axes = kwargs.get("full_axes")
        if kwargs.get("bounds") is not None or "batch_bounds" in kwargs:
            context = self._capture_context_for_page(view_id, page)
            full = selection_for(context, e_flip=bool((context or {}).get("e_flip")))
            try:
                if "batch_bounds" in kwargs:
                    batch = kwargs["batch_bounds"]
                    if ("bounds" in kwargs or not isinstance(batch, (tuple, list))
                            or not 1 <= len(batch) <= 16
                            or not kwargs.get("page_id")
                            or kwargs.get("expected_revision") is None):
                        raise ValueError("批量框选需要 page_id、当前选区修订及 1–16 组边界。")
                    names = kwargs.get("names")
                    if names is not None:
                        if not isinstance(names, (tuple, list)) or len(names) != len(batch):
                            raise ValueError("names 长度须与 batch_bounds 一致。")
                        names = [str(n or "").strip() for n in names]
                    boxes = [self._positioned_box(full, item, full_axes=full_axes) for item in batch]
                    return self._commit_boxes(view_id, page.page_id, boxes, names=names)
                box = self._positioned_box(full, kwargs["bounds"], full_axes=full_axes)
                single_name = kwargs.get("name")
                names = [str(single_name or "").strip()] if single_name is not None else None
                return self._commit_boxes(view_id, page.page_id, [box], names=names)
            except (ValueError, OverflowError) as exc:
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value,
                        "message": str(exc) or "请核对目标和坐标。三维选区须提供完整 6 边界或显式 full_axes=['E']。"}

        if kwargs.get("allow_default") is False:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value,
                    "message": "请显式提供 bounds 或 batch_bounds，禁止空参数创建默认框。"}

        # 兼容只传视图、请求打开交互默认框的旧命令。显式坐标写入不切焦点。
        if kwargs.get("view_id") and view_id != self.active_view_id():
            workspace = self._service(CORE_WORKSPACE)
            receipt = _service_call(workspace, "activate_view", view_id)
            if not getattr(receipt, "ok", False) or self.resolve_target(page.page_id, view_id)[0] is None:
                return {"ok": False, "code": "stale_target", "message": "无法激活目标视图。"}
        if not view_id or view_id != self.active_view_id():
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value,
                    "message": "后台页面需要显式提供框选边界。"}
        selection_id = self.menu_add_selection()
        state = self._views.get(view_id)
        return {
            "ok": selection_id is not None,
            "code": ErrorCode.OK.value if selection_id is not None else ErrorCode.INVALID_PARAMS.value,
            "message": "" if selection_id is not None else "无法新建选区。",
            "view_id": view_id,
            "page_id": getattr(state, "page_id", None),
            "selection_id": selection_id,
        }

    @_selection_command()
    def command_draft_selections(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        """临时选区草稿增删改查/命名/激活（不改动正式 PageSelections 与画布焦点）。"""
        op = str(kwargs.get("op") or "list").strip().lower()
        page_id, view_id = page.page_id, vid
        store = self._draft_store()

        def _serialize() -> List[Dict[str, Any]]:
            return [
                {
                    "selection_id": entry.selection_id,
                    "instance_uid": int(getattr(entry, "instance_uid", 0) or 0),
                    "name": entry.name,
                    "label": entry.label,
                    "draft": True,
                    "selection": entry.selection.to_dict() if entry.selection is not None else None,
                }
                for entry in store.entries_for_page(page_id)
            ]

        if op == "list":
            return {
                "ok": True,
                "page_id": page_id,
                "view_id": view_id or None,
                "active_id": store.active_id(page_id),
                "entries": _serialize(),
            }
        if op == "clear":
            store.clear_page(page_id)
            return {"ok": True, "page_id": page_id, "active_id": None, "entries": []}
        if op == "activate":
            sid = kwargs.get("selection_id")
            if type(sid) is not int or not store.set_active(page_id, sid):
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "临时选区编号不存在。"}
            return {"ok": True, "page_id": page_id, "active_id": store.active_id(page_id), "entries": _serialize()}
        if op == "remove":
            sid = kwargs.get("selection_id")
            if type(sid) is not int or not store.remove(page_id, sid):
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "临时选区编号不存在。"}
            return {"ok": True, "page_id": page_id, "active_id": store.active_id(page_id), "entries": _serialize()}
        if op == "rename":
            sid = kwargs.get("selection_id")
            name = kwargs.get("name")
            if type(sid) is not int or not isinstance(name, str) or store.entry(page_id, sid) is None:
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "临时选区编号或名称无效。"}
            store.rename(page_id, sid, name)
            return {"ok": True, "page_id": page_id, "active_id": store.active_id(page_id), "entries": _serialize()}
        if op in ("add", "batch_add", "update"):
            if page is None:
                workspace = self._service(CORE_WORKSPACE)
                page = _service_call(workspace, "get_page", page_id)
            context = self._capture_context_for_page(view_id, page) if page is not None else None
            full = selection_for(context, e_flip=bool((context or {}).get("e_flip")))
            full_axes = kwargs.get("full_axes")
            try:
                if op == "batch_add":
                    batch = kwargs.get("batch_bounds")
                    if not isinstance(batch, (tuple, list)) or not 1 <= len(batch) <= 16:
                        raise ValueError("batch_bounds 须提供 1–16 组边界。")
                    names = kwargs.get("names")
                    if names is not None and (not isinstance(names, (tuple, list)) or len(names) != len(batch)):
                        raise ValueError("names 长度须与 batch_bounds 一致。")
                    boxes = [self._positioned_box(full, item, full_axes=full_axes) for item in batch]
                    if self._is_path_slice_page(page) and context is not None:
                        boxes = [
                            self._capture_path_selection(page, context, item, recompute_logical=True) or item
                            for item in boxes
                        ]
                    with store.add_batch(page_id, boxes, names=names) as ids:
                        pass
                    return {
                        "ok": True,
                        "page_id": page_id,
                        "selection_ids": ids,
                        "active_id": store.active_id(page_id),
                        "entries": _serialize(),
                    }
                if op == "add":
                    box = self._positioned_box(full, kwargs.get("bounds"), full_axes=full_axes)
                    if self._is_path_slice_page(page) and context is not None:
                        prepared = self._capture_path_selection(page, context, box, recompute_logical=True)
                        if prepared is not None:
                            box = prepared
                    sid = store.add(page_id, box, name=str(kwargs.get("name") or ""))
                    return {
                        "ok": sid is not None,
                        "page_id": page_id,
                        "selection_id": sid,
                        "active_id": store.active_id(page_id),
                        "entries": _serialize(),
                    }
                # op == "update"
                sid = kwargs.get("selection_id")
                if type(sid) is not int or store.entry(page_id, sid) is None:
                    raise ValueError("临时选区编号不存在。")
                if "bounds" in kwargs and kwargs["bounds"] is not None:
                    box = self._positioned_box(full, kwargs["bounds"], full_axes=full_axes)
                    if self._is_path_slice_page(page) and context is not None:
                        prepared = self._capture_path_selection(page, context, box, recompute_logical=True)
                        if prepared is not None:
                            box = prepared
                    store.replace_selection(page_id, sid, box)
                if "name" in kwargs and isinstance(kwargs["name"], str):
                    store.rename(page_id, sid, kwargs["name"])
                return {
                    "ok": True,
                    "page_id": page_id,
                    "selection_id": sid,
                    "active_id": store.active_id(page_id),
                    "entries": _serialize(),
                }
            except (ValueError, OverflowError) as exc:
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc) or "临时选区边界无效。"}
        return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": f"不支持的临时选区操作：{op}"}

    @_selection_command("commit_draft")
    def command_commit_draft_selections(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        """将指定页的全部临时选区草稿原子提交为正式选区并清空草稿。"""
        page_id, view_id = page.page_id, vid
        store = self._draft_store()
        entries = list(store.entries_for_page(page_id))
        if not entries:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "当前页面没有待提交的临时选区草稿。"}
        boxes = [entry.selection for entry in entries]
        names = [entry.name for entry in entries]
        result = self._commit_boxes(view_id, page_id, boxes, names=names)
        if result.get("ok"):
            store.clear_page(page_id)
            result["committed_from_draft"] = True
        return result

    @_selection_command("update")
    def command_update_selection(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        return self._edit_selection(page, vid, kwargs)

    def _edit_selection(self, page, vid, kwargs):
        page_id, view_id = page.page_id, vid
        sid = kwargs.get("selection_id")
        self._ensure_controllers()
        store = self._selection_controller.page_selections
        if type(sid) is not int or store.entry(page_id, sid) is None:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "选区编号不存在。"}
        updated_bounds = None
        if "bounds" in kwargs and kwargs["bounds"] is not None:
            context = self._capture_context_for_page(view_id, page) if page is not None else None
            full = selection_for(context, e_flip=bool((context or {}).get("e_flip")))
            try:
                box = self._positioned_box(full, kwargs["bounds"], full_axes=kwargs.get("full_axes"))
            except (ValueError, OverflowError) as exc:
                return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": str(exc) or "选区边界无效。"}
            if self._is_path_slice_page(page) and context is not None:
                prepared = self._capture_path_selection(page, context, box, recompute_logical=True)
                if prepared is not None:
                    box = prepared
            store.replace_selection(page_id, sid, box)
            updated_bounds = list(box.bounds)
        if "name" in kwargs and isinstance(kwargs["name"], str):
            store.rename(page_id, sid, kwargs["name"])
        self._selection_controller._refresh_after_geometry_change([page_id])
        self._refresh_overlays_for_page_ids([page_id])
        entry = store.entry(page_id, sid)
        return {
            "ok": True,
            "page_id": page_id,
            "view_id": view_id or None,
            "selection_id": sid,
            "name": entry.name if entry is not None else "",
            "label": entry.label if entry is not None else f"Z{sid}",
            "bounds": updated_bounds or (list(entry.selection.bounds) if entry and entry.selection else None),
        }

    @_selection_command("rename")
    def command_rename_selection(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        if "name" not in kwargs or not isinstance(kwargs.get("name"), str):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "请提供有效的选区名称。"}
        return self._edit_selection(page, vid, {"selection_id": kwargs.get("selection_id"), "name": kwargs["name"]})

    @_selection_command("remove")
    def command_remove_selection(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        page_id = page.page_id
        sid = kwargs.get("selection_id")
        if not page_id or type(sid) is not int:
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "请提供有效的页面与选区编号。"}
        self._ensure_controllers()
        store = self._selection_controller.page_selections
        if not store.remove(page_id, sid):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": f"选区 Z{sid} 不存在。"}
        self._selection_controller._refresh_after_geometry_change([page_id])
        self._refresh_overlays_for_page_ids([page_id])
        return {
            "ok": True,
            "page_id": page_id,
            "removed_id": sid,
            "active_id": store.active_id(page_id),
            "remaining_ids": [e.selection_id for e in store.entries_for_page(page_id)],
        }

    @_selection_command("clear")
    def command_clear_selections(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        page_id = page.page_id
        self._ensure_controllers()
        store = self._selection_controller.page_selections
        removed = len(store.entries_for_page(page_id))
        store.clear_page(page_id)
        self._selection_controller._refresh_after_geometry_change([page_id])
        self._refresh_overlays_for_page_ids([page_id])
        return {"ok": True, "page_id": page_id, "removed_count": removed}

    @_selection_command("activate")
    def command_activate_selection(self, page, vid, **kwargs: Any) -> Dict[str, Any]:
        page_id = page.page_id
        sid = kwargs.get("selection_id")
        if not page_id or (sid is not None and type(sid) is not int):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "请提供有效的页面与选区编号。"}
        self._ensure_controllers()
        store = self._selection_controller.page_selections
        if not store.set_active(page_id, sid):
            return {"ok": False, "code": ErrorCode.INVALID_PARAMS.value, "message": "选区编号不存在。"}
        self._selection_controller._refresh_after_geometry_change([page_id])
        self._refresh_overlays_for_page_ids([page_id])
        return {"ok": True, "page_id": page_id, "active_id": store.active_id(page_id)}

    # ------------------------------------------------------------------ 停用
    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        canvas = self._service(CORE_CANVAS)
        for view_id, state in list(self._views.items()):
            if canvas is not None:
                try:
                    canvas.deactivate_tool(view_id, reason="plugin_unloaded")
                except Exception:
                    pass
            self._release_layer(state.layer)
            state.layer = None
        self._views.clear()
        self._remembered_views.clear()
        self._gestures.clear()
        self._revisions.clear()
        self._buttons.clear()
        if self._controllers_ready:
            try:
                self._crop_controller.selection_changed.disconnect(self._on_crop_selection_changed)
            except Exception:
                pass
            try:
                self._crop_controller.apply_requested.disconnect(self._on_crop_apply_requested)
            except Exception:
                pass
            try:
                self._selection_controller.selection_changed.disconnect(self._on_selection_changed)
            except Exception:
                pass
            try:
                self._selection_controller.entries_changed.disconnect(self._on_selection_entries_changed)
                self._selection_controller.committed.disconnect(self._on_ui_commit)
            except Exception:
                pass
            try:
                self._crop_controller.dispose()
            except Exception:
                pass
            try:
                self._selection_controller.dispose()
            except Exception:
                pass
        self._crop_controller = None
        self._selection_controller = None
        self._controllers_ready = False
        self.ctx = None


__all__ = ["CropSelectionManager"]
