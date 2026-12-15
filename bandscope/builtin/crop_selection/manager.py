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
import weakref
from dataclasses import dataclass, replace
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

from bandscope.contracts.canvas import (
    Box3D,
    EventAction,
    Handle2D,
    Handle3D,
    Label3D,
    OverlayStyle,
    PointerEvent2D,
    PointerEvent3D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.data import DataKind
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
from bandscope.builtin.crop_selection.model import (
    CROP_TOOL_ID,
    CropActionResult,
    EVENT_APPLIED,
    EVENT_DRAFT_CHANGED,
    EVENT_ENTRIES_CHANGED,
    EVENT_SELECTION_CHANGED,
    EVENT_TOOL_ACTIVATED,
    EVENT_TOOL_DEACTIVATED,
    SELECTION_TOOL_ID,
    apply_selection,
    build_child_params,
    build_crop_context,
    canonical_region_selection,
    capture_geometry,
    default_box_selection,
    default_crop_selection,
)

_LOGGER = logging.getLogger("bandscope.crop_selection")

#: 叠加层内部 ID 前缀（按图层隔离，图层归属由画布服务绑定到本插件）。
_BOX_PREFIX = "crop_selection"
_CROP_BOX_ID = f"{_BOX_PREFIX}:crop:box"
_CROP_HANDLE_PREFIX = f"{_BOX_PREFIX}:crop:handle:"

_ACTIVE_STYLE = OverlayStyle(
    color="#ff8a00", alpha=1.0, line_width=2.0, fill=False, z_order=61, visible=True
)
_INACTIVE_STYLE = OverlayStyle(
    color="#5aa9ff", alpha=0.9, line_width=1.5, fill=False, z_order=60, visible=True
)
_HANDLE_STYLE = OverlayStyle(
    color="#ff8a00", alpha=1.0, line_width=1.0, fill=True, z_order=63, visible=True
)
_LABEL_STYLE = OverlayStyle(
    color="#ff8a00", alpha=1.0, line_width=1.0, fill=False, z_order=64, visible=True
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
    moved: bool = False


def _service_call(service: Any, name: str, *args: Any, **kwargs: Any) -> Any:
    if service is None:
        return None
    method = getattr(service, name, None)
    if not callable(method):
        return None
    return method(*args, **kwargs)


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
        self._gestures: Dict[str, _Gesture] = {}
        self._buttons: Dict[str, List[Any]] = {}
        self._disposed = False

    # ------------------------------------------------------------------ 控制器
    def _ensure_controllers(self) -> None:
        if self._controllers_ready:
            return
        from bandscope.builtin.crop_selection.crop_controls import CropController
        from bandscope.builtin.crop_selection.selection_box_controls import (
            SelectionBoxController,
        )

        crop = CropController()
        selection = SelectionBoxController()
        crop.selection_changed.connect(self._on_crop_selection_changed)
        crop.apply_requested.connect(self._on_crop_apply_requested)
        selection.selection_changed.connect(self._on_selection_changed)
        selection.entries_changed.connect(self._on_selection_entries_changed)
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

    def _capture_context_for_page(self, view_id: str, page: Any) -> Optional[Dict[str, Any]]:
        if page is None:
            return None
        data = self._service(CORE_DATA)
        canvas = self._service(CORE_CANVAS)
        snapshot = None
        if canvas is not None:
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
                    view_id=view_id,
                    page_id=str(getattr(page, "page_id", "") or ""),
                    scope="displayed_current",
                )
            except Exception:
                snapshot = None
        if snapshot is None:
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

    # ------------------------------------------------------------------ 工具栏按钮同步
    def register_button(self, tool_id: str, button: Any) -> None:
        entries = self._buttons.setdefault(str(tool_id), [])
        entries.append(weakref.ref(button))
        active = any(state.tool_id == str(tool_id) for state in self._views.values())
        self._set_button_checked(button, active)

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
            active = any(state.tool_id == tid for state in self._views.values())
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
            if view_id is not None and canvas is not None:
                state = self._views.get(view_id)
                if state is not None and state.tool_id == tool_id:
                    try:
                        canvas.deactivate_tool(view_id, reason="toolbar")
                    except Exception:
                        self.logger.debug("工具栏关闭工具失败", exc_info=True)
            self._sync_buttons(tool_id)
            return False
        if view_id is None or canvas is None:
            self._sync_buttons(tool_id)
            return False
        try:
            ok = bool(canvas.activate_tool(view_id, tool_id))
        except Exception:
            self.logger.exception("激活裁剪/框选工具失败")
            ok = False
        if not ok:
            self._sync_buttons(tool_id)
            return False
        if str(kind) == "crop":
            self.show_popup_for_view(view_id, anchor=anchor_widget)
        self._sync_buttons(tool_id)
        return True

    # ------------------------------------------------------------------ 工具生命周期
    def tool_activated(self, tool_id: str, view_id: str) -> None:
        if self._disposed:
            return
        tool_id = str(tool_id)
        view_id = str(view_id)
        if not view_id:
            return
        canvas = self._service(CORE_CANVAS)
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
        state = _ViewToolState(
            view_id=view_id,
            tool_id=tool_id,
            page=page,
            page_id=str(getattr(page, "page_id", "") or ""),
            context=context,
            layer=layer,
        )
        self._views[view_id] = state
        self._gestures.pop(view_id, None)
        self._deactivate_other_controller(tool_id)
        if page is not None and context is not None:
            # 打开工具时保证当前页有且仅有一个默认草稿/首个框选。
            self._sync_controller_for_view(state, create_default=True)
        self.refresh_overlay(view_id)
        self._sync_buttons(tool_id)
        self._publish(
            EVENT_TOOL_ACTIVATED,
            {
                "view_id": view_id,
                "page_id": state.page_id,
                "tool_id": tool_id,
            },
        )

    def tool_deactivated(self, tool_id: str, view_id: str, reason: str = "preempted") -> None:
        tool_id = str(tool_id)
        view_id = str(view_id)
        state = self._views.get(view_id)
        if state is not None and state.tool_id == tool_id:
            self._views.pop(view_id, None)
            self._gestures.pop(view_id, None)
            self._release_layer(state.layer)
        remaining = [item for item in self._views.values() if item.tool_id == tool_id]
        if not remaining:
            self._deactivate_controller_for(tool_id)
        else:
            self._sync_controller_for_view(remaining[-1], create_default=False)
        self._sync_buttons(tool_id)
        self._publish(
            EVENT_TOOL_DEACTIVATED,
            {"view_id": view_id, "tool_id": tool_id, "reason": str(reason)},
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
        self, state: _ViewToolState, *, create_default: bool = False
    ) -> None:
        if state is None or state.context is None or not state.page_id:
            return
        e_flip = bool(state.context.get("e_flip", False))
        if state.tool_id == CROP_TOOL_ID:
            crop = self.crop_controller
            if crop.page_id != state.page_id or crop._context is not state.context:
                crop.activate(state.page_id, state.context, e_flip=e_flip)
            crop.enabled = True
            if create_default and crop.selection is None:
                crop.ensure_draft()
        elif state.tool_id == SELECTION_TOOL_ID:
            selection = self.selection_controller
            if selection.page_id != state.page_id or selection._context is not state.context:
                selection.activate(state.page_id, state.context, e_flip=e_flip)
            selection.enabled = True
            if create_default and selection.page_id is not None and selection.active_selection_id is None:
                selection.add_selection()

    def _refresh_state_page(self, state: _ViewToolState, page_id: str) -> bool:
        page = None
        workspace = self._service(CORE_WORKSPACE)
        if workspace is not None:
            try:
                page = _service_call(workspace, "get_page", str(page_id))
            except Exception:
                page = None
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
        if state.tool_id == CROP_TOOL_ID:
            crop = self.crop_controller
            crop.activate(state.page_id, context, e_flip=bool(context.get("e_flip", False)))
            crop.enabled = True
            if crop.selection is None:
                crop.ensure_draft()
        else:
            selection = self.selection_controller
            selection.activate(state.page_id, context, e_flip=bool(context.get("e_flip", False)))
            selection.enabled = True
            if selection.active_selection_id is None:
                selection.add_selection()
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
        if view not in ("3d", "2d", "1d"):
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
            for entry in page_selections.entries_for_page(state.page_id):
                if entry.selection is None:
                    continue
                boxes.append(
                    (
                        int(entry.selection_id),
                        entry.selection,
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
                style = _ACTIVE_STYLE if active else _INACTIVE_STYLE
                box_id = self._box_id(selection_id)
                items.append(
                    Box3D(
                        box_id,
                        ((x0, x1), (y0, y1), (e0, e1)),
                        selectable_faces=True,
                        style=style,
                    )
                )
                if label:
                    items.append(
                        Label3D(
                            f"{_BOX_PREFIX}:selection:{selection_id}:label",
                            label_position((x0, x1, y0, y1, e0, e1), "3d"),
                            label,
                            style=_LABEL_STYLE,
                        )
                    )
                if active:
                    for name, xyz in handle_layout((x0, x1, y0, y1, e0, e1), "3d").items():
                        items.append(
                            Handle3D(
                                self._handle_id(selection_id, name),
                                xyz,
                                radius_px=8.0,
                                cursor=handle_cursor(name),
                                style=_HANDLE_STYLE,
                            )
                        )
            else:
                x0, x1 = sorted((bounds[0], bounds[1]))
                y0, y1 = sorted((bounds[2], bounds[3]))
                style = _ACTIVE_STYLE if active else _INACTIVE_STYLE
                box_id = self._box_id(selection_id)
                items.append(Rect2D(box_id, x0, y0, x1, y1, style=style))
                if label:
                    items.append(
                        Text2D(
                            f"{_BOX_PREFIX}:selection:{selection_id}:label",
                            label_position((x0, x1, y0, y1), "2d"),
                            label,
                            style=_LABEL_STYLE,
                        )
                    )
                if active:
                    for name, xy in handle_layout((x0, x1, y0, y1), "2d").items():
                        items.append(
                            Handle2D(
                                self._handle_id(selection_id, name),
                                xy,
                                hit_radius_px=8.0,
                                cursor=handle_cursor(name),
                                style=_HANDLE_STYLE,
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
        if self._controllers_ready:
            try:
                self._crop_controller.remove_page(page_id)
            except Exception:
                pass
            try:
                self._selection_controller.remove_page(page_id)
            except Exception:
                pass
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
                    self._sync_buttons(state.tool_id)

    def on_workspace_focus_changed(self, payload: Mapping[str, Any]) -> None:
        """焦点切换：把控制器同步到仍持有活动工具的聚焦视图。"""
        if self._disposed or not isinstance(payload, Mapping):
            return
        view_id = str(payload.get("view_id") or "")
        state = self._views.get(view_id)
        if state is None or state.context is None:
            return
        self._sync_controller_for_view(state)
        self.refresh_overlay(view_id)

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
    def show_popup_for_view(self, view_id: str, *, anchor: Any = None) -> bool:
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
                widget = anchor if anchor is not None else self._first_button(CROP_TOOL_ID)
                crop.popup.show_near(widget, view_key=state.view_id, view_rect=None)
                return True
            selection = self.selection_controller
            if selection.page_id != state.page_id or selection.active_selection_id is None:
                return False
            selection._sync_popup()
            widget = anchor if anchor is not None else self._first_button(SELECTION_TOOL_ID)
            selection.popup.show_near(widget, view_key=state.view_id, view_rect=None)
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
            if not self._refresh_state_page(state, event_page_id):
                return EventAction.PASS_THROUGH
        if state.context is None:
            return EventAction.PASS_THROUGH
        if not self._controllers_ready and phase == "press":
            # 无 Qt 环境下控制器尚未创建时无法维护草稿/条目，直接放行。
            return EventAction.PASS_THROUGH
        if view_id not in self._gestures:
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
            if getattr(event, "data_xy", None) is None:
                return EventAction.PASS_THROUGH
            target = self._resolve_target_2d(state, event)
            if target is None:
                return EventAction.PASS_THROUGH
            selection_id, handle_name = target
            selection = self._selection_for_state(state, selection_id)
            if selection is None:
                return EventAction.PASS_THROUGH
            self._activate_selection_id(state, selection_id)
            data = tuple(float(v) for v in event.data_xy)
            gesture = _Gesture(
                tool_id=state.tool_id,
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
                self.show_popup_for_view(view_id)
            return EventAction.CONSUME
        return EventAction.PASS_THROUGH

    def _resolve_target_2d(
        self, state: _ViewToolState, event: PointerEvent2D
    ) -> Optional[Tuple[Optional[int], str]]:
        hit_handle = getattr(event, "hit_handle_id", None)
        hit_overlay = getattr(event, "hit_overlay_id", None)
        parsed = self._parse_hit_ids(hit_overlay, hit_handle)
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
            self._activate_selection_id(state, selection_id)
            current = self._pointer_data_3d(state.view_id, event)
            if current is None:
                layout = handle_layout(selection.bounds, "3d")
                fallback = layout.get(handle_name) or layout.get("c")
                if fallback is None:
                    return EventAction.PASS_THROUGH
                current = tuple(float(v) for v in fallback)
            gesture = _Gesture(
                tool_id=state.tool_id,
                selection_id=selection_id,
                target_kind=self._target_kind(state),
                handle=handle_name,
                start_data=current,
                last_data=current,
                press_viewport=(float(event.viewport_xy[0]), float(event.viewport_xy[1])),
                start_selection=selection,
                last_selection=selection,
            )
            self._gestures[view_id] = gesture
            return EventAction.CONSUME
        if phase == "move":
            gesture = self._gestures.get(view_id)
            if gesture is None:
                return EventAction.PASS_THROUGH
            current = self._pointer_data_3d(view_id, event)
            if current is not None:
                gesture.last_data = current
            gesture.moved = gesture.moved or self._moved_beyond_slop(gesture, event)
            self._apply_gesture_update(state, gesture, gesture.last_data)
            return EventAction.CONSUME
        if phase == "release":
            gesture = self._gestures.pop(view_id, None)
            if gesture is None:
                return EventAction.PASS_THROUGH
            current = self._pointer_data_3d(view_id, event)
            if current is not None:
                gesture.last_data = current
                self._apply_gesture_update(state, gesture, current)
            gesture.moved = gesture.moved or self._moved_beyond_slop(gesture, event)
            self._commit_gesture(state, gesture)
            if not gesture.moved:
                self.show_popup_for_view(view_id)
            return EventAction.CONSUME
        return EventAction.PASS_THROUGH

    def _resolve_target_3d(
        self, state: _ViewToolState, event: PointerEvent3D
    ) -> Optional[Tuple[Optional[int], str]]:
        hit_handle = getattr(event, "hit_handle_id", None)
        hit_overlay = getattr(event, "hit_overlay_id", None)
        parsed = self._parse_hit_ids(hit_overlay, hit_handle)
        if parsed is not None:
            return parsed
        # 未预填命中信息时按可视投影近似判断手柄/盒体。
        canvas = self._service(CORE_CANVAS)
        viewport = getattr(event, "viewport_xy", None)
        candidates = self._selection_candidates(state)
        if canvas is not None and viewport is not None:
            for selection_id, selection, active in reversed(candidates):
                if not active:
                    continue
                for name, xyz in handle_layout(selection.bounds, "3d").items():
                    try:
                        world = canvas.map_3d_data_to_world(state.view_id, xyz)
                        display = (
                            canvas.map_3d_world_to_display(state.view_id, world)
                            if world is not None
                            else None
                        )
                    except Exception:
                        display = None
                    if display is None:
                        continue
                    if math.hypot(display[0] - viewport[0], display[1] - viewport[1]) <= 8.0:
                        return selection_id, name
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
        selection = self._selection_for_state(state, gesture.selection_id)
        if selection is None:
            return
        base = gesture.start_selection
        try:
            if gesture.handle == "c":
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
        changed = self._update_selection(state, gesture.selection_id, updated, notify=False)
        if changed:
            self.refresh_overlay(state.view_id)

    def _update_selection(
        self, state: _ViewToolState, selection_id: Optional[int], selection: Any, *, notify: bool
    ) -> bool:
        if not self._controllers_ready:
            return False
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
        selection = self._selection_for_state(state, gesture.selection_id)
        if selection is None:
            return
        if selection != gesture.start_selection:
            if gesture.tool_id == CROP_TOOL_ID:
                self.crop_controller.set_selection(selection, notify=True)
            else:
                controller = self.selection_controller
                active_id = controller.active_selection_id
                target_id = gesture.selection_id if gesture.selection_id is not None else active_id
                if target_id is not None:
                    controller.update_selection(target_id, selection, notify=True)
        self.refresh_overlay(state.view_id)

    def _cancel_gesture(self, view_id: str, state: _ViewToolState) -> None:
        gesture = self._gestures.pop(view_id, None)
        if gesture is None:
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
        if context is None and state is not None:
            context = state.context
        if context is None:
            return view_id, state, page, None, "当前页面没有可用的显示数据。"
        return view_id, state, page, context, None

    def execute_crop(
        self,
        view_id: Optional[str],
        operation: str = "crop",
        *,
        source: str = "",
        selection: Any = None,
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
        if selection is None:
            selection = self._draft_selection_for(page_id, context)
        if selection is None:
            message = "当前没有可用的裁剪范围。"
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
        selection = replace(selection, operation=operation_value)
        rotation_angle = float(context.get("rotation_angle", 0.0) or 0.0)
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
            params = build_child_params(source_params, region)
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

    def command_apply_crop(self, **kwargs: Any) -> Dict[str, Any]:
        view_id = kwargs.get("view_id")
        result = self.execute_crop(
            str(view_id) if view_id else None,
            "erase" if bool(kwargs.get("erase")) else "crop",
            source="command",
        )
        return result.to_dict()

    def command_apply_erase(self, **kwargs: Any) -> Dict[str, Any]:
        view_id = kwargs.get("view_id")
        result = self.execute_crop(
            str(view_id) if view_id else None, "erase", source="command"
        )
        return result.to_dict()

    def command_list_selections(self, **kwargs: Any) -> Dict[str, Any]:
        view_id = str(kwargs.get("view_id") or self.active_view_id() or "")
        page = self._page_for_view(view_id) if view_id else None
        page_id = str(getattr(page, "page_id", "") or "")
        entries: List[Dict[str, Any]] = []
        active_id = None
        if self._controllers_ready and page_id:
            page_selections = self._selection_controller.page_selections
            active_id = page_selections.active_id(page_id)
            for entry in page_selections.entries_for_page(page_id):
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
        return {
            "ok": bool(page_id),
            "view_id": view_id or None,
            "page_id": page_id or None,
            "active_id": active_id,
            "entries": entries,
        }

    def command_add_selection(self, **kwargs: Any) -> Dict[str, Any]:
        view_id = str(kwargs.get("view_id") or self.active_view_id() or "")
        if not view_id:
            return {"ok": False, "code": ErrorCode.NO_SOURCE_PAGE.value, "message": "当前没有活动视图。", "selection_id": None}
        # 允许显式指定视图时先激活该视图。
        workspace = self._service(CORE_WORKSPACE)
        if kwargs.get("view_id") and workspace is not None:
            try:
                workspace.activate_view(view_id)
            except Exception:
                pass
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
        self._gestures.clear()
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
