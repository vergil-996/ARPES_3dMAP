# -*- coding: utf-8 -*-
"""builtin.slicing 运行时：页型提供者、路径工具预览、底条同步与界面动作。"""
from __future__ import annotations

import copy
import logging
import math
from typing import Any, Dict, List, Mapping, Optional

import numpy as np

from bandscope.contracts.canvas import Handle2D, OverlayStyle, Polyline2D, Text2D
from bandscope.contracts.data import DataKind, DataSnapshot
from bandscope.contracts.services import CORE_CANVAS, CORE_SHELL, CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.core.path_slice import (
    PATH_DRAFT_KEY,
    PATH_SOURCE_KEY,
    PathNode,
    PathSegmentStyle,
    PathSliceModel,
    common_segment_values,
    draft_nodes,
    write_draft,
)
from bandscope.rendering.path_slice import clamp_viewport, full_viewport, viewport_for_segment

from .axis_pages import AxisIntegralCropProvider, AxisIntegralProvider
from .common import (
    AXIS_KEYS,
    AXIS_PLANE_NAMES,
    LAYER_DRAFT,
    MAX_PATH_NODES,
    MIN_PATH_NODES,
    PAGE_KIND_AXIS_INTEGRAL,
    PAGE_KIND_AXIS_INTEGRAL_CROP,
    PAGE_KIND_PATH_SLICE,
    PLUGIN_ID,
    SOURCE_SETTING_KEYS,
    TOOL_PATH_SLICE,
    axis_interval_params,
    home_slice_axis,
    index_to_physical,
    page_params,
    source_settings,
)
from .path_pages import PathSliceProvider, compute_path_model
from .path_tool import PathSliceTool
from .samplers import PathSamplerCatalog

_LOGGER = logging.getLogger("bandscope.slicing")

#: 懒加载的路径节点改名对话框类（首次打开时才导入 Qt 控件；测试可替换）。
PathNodeRenameDialog = None


def _rename_dialog_class():
    global PathNodeRenameDialog
    if PathNodeRenameDialog is None:
        from .path_slice_controls import PathNodeRenameDialog as dialog_cls

        PathNodeRenameDialog = dialog_cls
    return PathNodeRenameDialog


class SlicingRuntime:
    """单个 builtin.slicing 插件实例持有的运行时状态。"""

    def __init__(self, ctx, *, workspace=None, data=None, canvas=None, shell=None, compute=None):
        self._ctx = ctx
        self._logger = getattr(ctx, "logger", None) or _LOGGER
        self._workspace = workspace
        self._data = data
        self._canvas = canvas
        self._shell = shell
        self._compute = compute
        self.axis_provider = AxisIntegralProvider(
            workspace=lambda: self._workspace,
            snapshot_resolver=self._source_result_snapshot,
            denoise_provider=self._denoise_pipeline,
        )
        self.axis_crop_provider = AxisIntegralCropProvider(
            workspace=lambda: self._workspace,
            snapshot_resolver=self._source_result_snapshot,
            denoise_provider=self._denoise_pipeline,
        )
        self.sampler_catalog = PathSamplerCatalog(ctx)
        self.path_provider = PathSliceProvider(
            snapshot_resolver=self._source_result_snapshot,
            sampler_catalog=self.sampler_catalog,
            denoise_provider=self._denoise_pipeline,
        )
        self.providers = [self.axis_provider, self.axis_crop_provider, self.path_provider]
        self.tool = PathSliceTool(self)
        self._preview_layers: Dict[str, Any] = {}
        self._remembered_path_views: Dict[str, str] = {}
        self._restoring_path_tool = False
        self._strip = None
        self._actions: List[Any] = []
        self._rename_requests: List[Dict[str, Any]] = []
        self._rename_dialog: Any = None
        self._published: List[tuple] = []
        self._context_cache: Dict[str, tuple] = {}
        self._context_menu: Optional[Dict[str, Any]] = None
        self._resolving_source_pages: set = set()
        self._closed = False

    # ------------------------------------------------------------------ 基础
    @property
    def workspace(self):
        return self._workspace

    @property
    def data(self):
        return self._data

    @property
    def canvas(self):
        return self._canvas

    @property
    def shell(self):
        return self._shell

    def _denoise_pipeline(self):
        if self._ctx is None:
            return None
        try:
            return self._ctx.get_service("builtin.denoise.pipeline", required=False)
        except Exception:
            return None

    def _publish(self, topic: str, payload: Dict[str, Any]) -> None:
        entry = (str(topic), dict(payload))
        self._published.append(entry)
        try:
            self._ctx.publish(topic, payload)
        except Exception:
            pass

    @property
    def published_events(self):
        return tuple(self._published)

    @property
    def rename_requests(self):
        return tuple(self._rename_requests)

    def _toast(self, level: str, message: str) -> None:
        if self._shell is None:
            return
        try:
            self._shell.show_toast(level, message)
        except Exception:
            pass

    def params_for(self, page) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        params = None
        if isinstance(provenance, dict):
            params = provenance.get("params")
        elif provenance is not None:
            try:
                params = provenance.get("params")
            except Exception:
                params = None
        return params if isinstance(params, dict) else {}

    def active_view(self):
        if self._workspace is None:
            return None
        try:
            return self._workspace.active_view()
        except Exception:
            return None

    def active_page(self):
        if self._workspace is None:
            return None
        try:
            page = self._workspace.active_page()
            if page is not None:
                return page
        except Exception:
            pass
        view = self.active_view()
        if view is None:
            return None
        page_id = getattr(view, "page_id", None)
        if not page_id:
            return None
        try:
            return self._workspace.get_page(str(page_id))
        except Exception:
            return None

    def page_for_view(self, view_id: str):
        if self._workspace is None:
            return None
        vid = str(view_id or "")
        if not vid:
            return None
        try:
            for record in self._workspace.list_views() or ():
                if str(getattr(record, "view_id", "")) == vid:
                    page_id = getattr(record, "page_id", None)
                    if page_id:
                        return self._workspace.get_page(str(page_id))
                    return None
        except Exception:
            return None
        return None

    def page_for_reference(self, *, page_id: Optional[str] = None, view_id: Optional[str] = None):
        if page_id and self._workspace is not None:
            try:
                page = self._workspace.get_page(str(page_id))
                if page is not None:
                    return page
            except Exception:
                pass
        if view_id:
            page = self.page_for_view(str(view_id))
            if page is not None:
                return page
        return self.active_page()

    def view_ids_for_page(self, page_id: str) -> List[str]:
        result: List[str] = []
        if self._workspace is None:
            return result
        try:
            for record in self._workspace.list_views() or ():
                if str(getattr(record, "page_id", "") or "") == str(page_id):
                    result.append(str(getattr(record, "view_id", "")))
        except Exception:
            pass
        return result

    # ------------------------------------------------------------------ 页面/动作
    def _view_id_for_page(self, page) -> str:
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return ""
        active = self.active_view()
        if active is not None and str(getattr(active, "page_id", "") or "") == page_id:
            view_id = str(getattr(active, "view_id", "") or "")
            if view_id:
                return view_id
        for view_id in self.view_ids_for_page(page_id):
            if view_id:
                return view_id
        return ""

    def _rendered_snapshot(self, page, view_id: Optional[str] = None):
        """优先取画布当前呈现快照（含裁剪链/派生结果/显示元数据）。"""
        if page is None:
            return None
        vid = str(view_id or "") or self._view_id_for_page(page)
        canvas = self._canvas
        if canvas is not None and vid:
            capture = getattr(canvas, "capture_view_snapshot", None)
            if callable(capture):
                try:
                    snapshot = capture(vid)
                except Exception:
                    snapshot = None
                if isinstance(snapshot, DataSnapshot):
                    return snapshot
        return None

    def _page_provider(self, page_kind: Any) -> Any:
        """按页型解析 ext.page_types 提供者（用于求派生结果页的显示快照）。"""
        kind = str(page_kind or "")
        if not kind:
            return None
        getter = getattr(self._ctx, "contributions", None)
        providers = ()
        if callable(getter):
            try:
                providers = getter(EXT_PAGE_TYPES) or ()
            except Exception:
                providers = ()
        for provider in providers:
            if str(getattr(provider, "page_kind", "") or "") == kind:
                return provider
        return None

    def _page_by_id_exact(self, page_id: Any):
        if self._workspace is None or not page_id:
            return None
        try:
            return self._workspace.get_page(str(page_id))
        except Exception:
            return None

    def _source_result_snapshot(
        self, page_id: Any, *, recipe=None, consumer=None, data=None, settings=None
    ):
        """派生结果页的当前显示结果；源页（主页）返回 None 走原始体抓取。

        优先使用画布当前呈现的只读快照（与用户看到的结果一致），无视图时由该页
        页型提供者按页面参数计算；2D/1D 结果页或无法解析时返回 None。
        """
        if recipe is not None:
            provider = self._page_provider(recipe["page_kind"])
            rebuild = getattr(provider, "compute_frozen_volume", None)
            if not callable(rebuild):
                raise ValueError("无法重建切片来源，请检查来源页插件。")
            return rebuild(consumer, data, recipe, settings)
        page = self._page_by_id_exact(page_id)
        if page is None:
            return None
        kind = str(getattr(page, "page_kind", "") or "")
        if kind in (
            "builtin:home",
            "home",
            PAGE_KIND_AXIS_INTEGRAL,
            PAGE_KIND_AXIS_INTEGRAL_CROP,
            PAGE_KIND_PATH_SLICE,
            "axis_integral",
            "axis_integral_crop",
        ):
            return None
        key = str(page_id)
        if key in self._resolving_source_pages:
            return None
        self._resolving_source_pages.add(key)
        try:
            snapshot = self._rendered_snapshot(page)
            if not (isinstance(snapshot, DataSnapshot) and snapshot.kind is DataKind.VOLUME_3D):
                snapshot = None
                provider = self._page_provider(kind)
                compute = getattr(provider, "compute_render_model", None)
                if callable(compute):
                    try:
                        snapshot = compute(page, self._data, None)
                    except Exception:
                        snapshot = None
            if not (isinstance(snapshot, DataSnapshot) and snapshot.kind is DataKind.VOLUME_3D):
                return None
            if self._same_as_displayed_source(page_id, snapshot):
                # 显示数据与来源原始体一致（如自定义来源页）：保留原始抓取 + 时间/帧聚合路径。
                return None
            return snapshot
        finally:
            self._resolving_source_pages.discard(key)

    def _same_as_displayed_source(self, page_id: Any, snapshot: DataSnapshot) -> bool:
        if self._data is None:
            return False
        try:
            displayed = self._data.capture_view_data(
                page_id=str(page_id), scope="displayed_current"
            )
        except Exception:
            return False
        if not isinstance(displayed, DataSnapshot) or displayed.kind is not DataKind.VOLUME_3D:
            return False
        left = np.asarray(displayed.array)
        right = np.asarray(snapshot.array)
        if left.shape != right.shape:
            return False
        try:
            return bool(np.array_equal(left, right, equal_nan=True))
        except TypeError:
            return bool(np.array_equal(left, right))

    def source_map_context(self, page, view_id: Optional[str] = None):
        """返回可作为折线路径来源的 2D XY 页面上下文；不兼容返回 None。"""
        if page is None:
            return None
        kind = str(getattr(page, "page_kind", "") or "")
        if kind == PAGE_KIND_PATH_SLICE:
            return None
        params = self.params_for(page)
        resolved_view = str(view_id or "") or self._view_id_for_page(page)
        page_id_key = str(getattr(page, "page_id", "") or "")
        cache_key = (
            page_id_key,
            kind,
            resolved_view,
            tuple(sorted((str(k), repr(v)[:160]) for k, v in params.items())),
        )
        cached = self._context_cache.get(page_id_key)
        if cached is not None and cached[0] == cache_key:
            return cached[1]
        model = self._rendered_snapshot(page, resolved_view)
        if model is None:
            if kind == PAGE_KIND_AXIS_INTEGRAL:
                try:
                    model = self.axis_provider.compute_render_model(page, self._data, None)
                except Exception:
                    model = None
            elif kind == PAGE_KIND_AXIS_INTEGRAL_CROP:
                try:
                    model = self.axis_crop_provider.compute_render_model(page, self._data, None)
                except Exception:
                    model = None
            elif self._data is not None:
                try:
                    model = self._data.capture_view_data(
                        page_id=page_id_key, scope="displayed_current"
                    )
                except Exception:
                    model = None
        if not isinstance(model, DataSnapshot) or model.kind is not DataKind.MAP_2D:
            return None
        axes = tuple(getattr(model, "axes", ()) or ())
        if len(axes) < 2:
            return None
        roles = (
            str(getattr(axes[0], "role", "") or ""),
            str(getattr(axes[1], "role", "") or ""),
        )
        if roles != ("X", "Y"):
            return None
        x_values = np.asarray(axes[0].values, dtype=np.float64).reshape(-1)
        y_values = np.asarray(axes[1].values, dtype=np.float64).reshape(-1)
        if x_values.size == 0 or y_values.size == 0:
            return None
        context = {
            "page": page,
            "snapshot": model,
            "x_values": x_values,
            "y_values": y_values,
            "params": params,
        }
        if len(self._context_cache) > 16:
            self._context_cache.clear()
        self._context_cache[page_id_key] = (cache_key, context)
        return context

    def path_context_for_event(self, *, page_id: Optional[str] = None, view_id: Optional[str] = None):
        page = self.page_for_reference(page_id=page_id, view_id=view_id)
        if page is None:
            return None
        return self.source_map_context(page, view_id=view_id)

    # ------------------------------------------------------------------ 预览叠加层
    def _draft_layer(self, view_id: str):
        if self._canvas is None:
            return None
        vid = str(view_id or "")
        if not vid:
            return None
        try:
            layer = self._canvas.acquire_overlay_layer(vid, LAYER_DRAFT, z_order=75)
        except Exception:
            return None
        self._preview_layers[vid] = layer
        return layer

    def preview_items_for(self, context):
        import bandscope.ui.theme as theme

        params = context["params"]
        nodes = draft_nodes(params)
        if not nodes:
            return []
        x_values = context["x_values"]
        y_values = context["y_values"]
        points = [
            (index_to_physical(x_values, node.x), index_to_physical(y_values, node.y))
            for node in nodes
        ]
        accent = str(theme.ACCENT)
        bg_fill = str(theme.BG_2)
        items = []
        if len(points) >= 2:
            items.append(
                Polyline2D(
                    id="path-draft-line",
                    points=tuple(points),
                    closed=False,
                    style=OverlayStyle(color=accent, alpha=0.92, line_width=1.7, z_order=76),
                )
            )
        for index, (point, node) in enumerate(zip(points, nodes)):
            items.append(
                Handle2D(
                    hit_id=f"path-node-{index}",
                    data_xy=point,
                    hit_radius_px=12.0,
                    cursor="cross",
                    style=OverlayStyle(
                        color=bg_fill,
                        outline_color=accent,
                        fill=True,
                        alpha=1.0,
                        line_width=1.6,
                        z_order=78,
                    ),
                )
            )
            items.append(
                Text2D(
                    id=f"path-draft-label:{index}",
                    data_xy=point,
                    text=f"  {node.label}",
                    style=OverlayStyle(color=accent, alpha=1.0, line_width=1.0, z_order=79),
                )
            )
        return items

    def show_preview(self, view_id: str, page=None, context=None) -> None:
        vid = str(view_id or "")
        if not vid:
            return
        if page is None:
            page = self.page_for_reference(view_id=vid)
        if page is None or str(getattr(page, "page_kind", "")) == PAGE_KIND_PATH_SLICE:
            self.clear_preview(vid)
            return
        if context is None:
            context = self.source_map_context(page, view_id=vid)
        if context is None:
            self.clear_preview(vid)
            return
        layer = self._draft_layer(vid)
        if layer is None:
            return
        items = self.preview_items_for(context)
        try:
            layer.set_items(items)
        except Exception:
            pass

    def clear_preview(self, view_id: str) -> None:
        vid = str(view_id or "")
        layer = self._preview_layers.get(vid)
        if layer is None:
            return
        try:
            layer.clear()
        except Exception:
            self._preview_layers.pop(vid, None)

    def preview_items(self, view_id: str):
        """返回当前草稿预览叠加层项（经公开 OverlayLayerHandle.items()）。"""
        vid = str(view_id or "")
        layer = self._preview_layers.get(vid)
        if layer is None:
            layer = self._draft_layer(vid)
        if layer is None:
            return ()
        try:
            return tuple(layer.items())
        except Exception:
            return ()

    def after_draft_changed(self, page, view_id: str) -> None:
        vid = str(view_id or "")
        context = self.source_map_context(page, view_id=vid)
        if context is not None:
            self.show_preview(vid, page, context)
        params = self.params_for(page)
        count = len(draft_nodes(params))
        self._publish(
            "builtin.slicing.draft_changed",
            {"page_id": str(getattr(page, "page_id", "") or ""), "node_count": int(count), "view_id": vid},
        )

    def record_rename_request(self, page, index: int, label: str) -> None:
        request = {
            "page_id": str(getattr(page, "page_id", "") or ""),
            "index": int(index),
            "label": str(label or ""),
        }
        self._rename_requests.append(request)
        self._publish("builtin.slicing.path_node_rename_requested", dict(request))

    # ------------------------------------------------------------------ 草稿编辑（撤销 / 清除 / 改名）
    def _draft_target_page(self, page=None, view_id: Optional[str] = None):
        target = page
        if target is None and view_id:
            target = self.page_for_reference(view_id=str(view_id))
        if target is None:
            target = self.active_page()
        if target is None:
            return None
        if str(getattr(target, "page_kind", "") or "") == PAGE_KIND_PATH_SLICE:
            return None
        return target

    def _draft_views(self, page) -> List[str]:
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return []
        views = list(self.view_ids_for_page(page_id))
        active = self.active_view()
        if active is not None and str(getattr(active, "page_id", "") or "") == page_id:
            view_id = str(getattr(active, "view_id", "") or "")
            if view_id and view_id not in views:
                views.append(view_id)
        return views

    def _refresh_draft_views(self, page) -> None:
        views = self._draft_views(page)
        if not views:
            self.after_draft_changed(page, "")
            return
        for view_id in views:
            try:
                self.after_draft_changed(page, view_id)
            except Exception:
                self._logger.debug("路径草稿刷新失败（view_id=%s）", view_id, exc_info=True)

    def undo_last(self, page=None, view_id: Optional[str] = None) -> bool:
        """撤销上一点：弹出当前页面草稿的最后一个节点并经工作区写回。"""

        target = self._draft_target_page(page, view_id)
        if target is None:
            return False
        params = self.params_for(target)
        nodes = list(draft_nodes(params))
        if not nodes:
            return False
        nodes.pop()
        latest = self.write_path_draft(target, nodes) or target
        self._refresh_draft_views(latest)
        return True

    def clear_all(self, page=None, view_id: Optional[str] = None) -> bool:
        """清除所有选点：把草稿写为空列表并刷新预览。"""

        target = self._draft_target_page(page, view_id)
        if target is None:
            return False
        latest = self.write_path_draft(target, []) or target
        self._refresh_draft_views(latest)
        return True

    def request_node_rename(self, page, index: int, label: str):
        """双击节点：记录改名请求并打开 ``PathNodeRenameDialog``（非阻塞）。"""

        self.record_rename_request(page, index, label)
        return self.open_rename_dialog(page, index, label)

    def open_rename_dialog(self, page, index: int, label: str):
        dialog_cls = _rename_dialog_class()
        if dialog_cls is None:
            return None
        parent = None
        try:
            from PyQt5.QtWidgets import QApplication

            parent = QApplication.activeWindow()
        except Exception:
            parent = None
        previous = self._rename_dialog
        self._rename_dialog = None
        if previous is not None:
            try:
                previous.close()
                previous.deleteLater()
            except Exception:
                pass
        try:
            dialog = dialog_cls(parent, str(label or ""))
        except Exception:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        target_index = int(index)
        accepted_signal = getattr(dialog, "accepted", None)
        finished_signal = getattr(dialog, "finished", None)
        has_signals = accepted_signal is not None and finished_signal is not None
        if has_signals:
            try:
                accepted_signal.connect(
                    lambda _dialog=dialog, _page_id=page_id, _index=target_index: self._on_rename_accepted(
                        _dialog, _page_id, _index
                    )
                )
                finished_signal.connect(
                    lambda _result=0, _dialog=dialog: self._discard_rename_dialog(_dialog)
                )
            except Exception:
                has_signals = False
        self._rename_dialog = dialog
        if not has_signals:
            # 非 Qt 信号替身（测试替身）走同步 exec_ 回退；真实对话框使用非阻塞 open()。
            exec_ = getattr(dialog, "exec_", None)
            try:
                if callable(exec_):
                    result = exec_()
                    accepted_value = getattr(dialog, "Accepted", 1)
                    if result == accepted_value or result is True:
                        self._on_rename_accepted(dialog, page_id, target_index)
                else:
                    show = getattr(dialog, "show", None)
                    if callable(show):
                        show()
            except Exception:
                pass
            self._rename_dialog = None
            try:
                dialog.deleteLater()
            except Exception:
                pass
            return dialog
        try:
            opener = getattr(dialog, "open", None)
            if callable(opener):
                opener()
            else:
                show = getattr(dialog, "show", None)
                if callable(show):
                    show()
        except Exception:
            self._rename_dialog = None
            try:
                dialog.deleteLater()
            except Exception:
                pass
            return None
        return dialog

    def _on_rename_accepted(self, dialog, page_id: str, index: int) -> None:
        try:
            name = dialog.node_name()
        except Exception:
            return
        self.apply_node_rename(page_id, index, name)

    def _discard_rename_dialog(self, dialog) -> None:
        if self._rename_dialog is dialog:
            self._rename_dialog = None
        try:
            dialog.deleteLater()
        except Exception:
            pass

    def apply_node_rename(self, page_or_id, index: int, label: str):
        """把节点新名称写入路径草稿并经工作区契约刷新预览。"""

        if isinstance(page_or_id, str):
            if self._workspace is None:
                return None
            try:
                page = self._workspace.get_page(str(page_or_id))
            except Exception:
                page = None
        else:
            page = page_or_id
        if page is None:
            return None
        if str(getattr(page, "page_kind", "") or "") == PAGE_KIND_PATH_SLICE:
            return None
        name = str(label or "").strip()
        if not name:
            return None
        params = self.params_for(page)
        nodes = list(draft_nodes(params))
        try:
            target_index = int(index)
        except (TypeError, ValueError):
            return None
        if not 0 <= target_index < len(nodes):
            return None
        node = nodes[target_index]
        nodes[target_index] = PathNode(node.x, node.y, name)
        latest = self.write_path_draft(page, nodes) or page
        self._refresh_draft_views(latest)
        return latest

    def publish_draft_limit(self, page) -> None:
        self._publish(
            "builtin.slicing.draft_limit_reached",
            {"page_id": str(getattr(page, "page_id", "") or ""), "limit": int(MAX_PATH_NODES)},
        )

    # ------------------------------------------------------------------ 路径工具
    def on_path_tool_activated(self, view_id: str) -> None:
        vid = str(view_id or "")
        if vid:
            self._remembered_path_views.pop(vid, None)
        self._publish("builtin.slicing.path_selection_started", {"view_id": vid})
        page = self.page_for_reference(view_id=vid)
        if page is not None and str(getattr(page, "page_kind", "")) != PAGE_KIND_PATH_SLICE:
            context = self.source_map_context(page, view_id=vid)
            if context is not None:
                self.show_preview(vid, page, context)
        if not self._restoring_path_tool:
            self._toast("info", "左键落点，双击节点改名；右键生成、撤销或清除。")
        self.sync_actions()

    def on_path_tool_deactivated(self, view_id: str, reason: str = "preempted") -> None:
        vid = str(view_id or "")
        reason_text = str(reason or "")
        if vid:
            if reason_text == "view_unfocused":
                page = self.page_for_reference(view_id=vid)
                pid = str(getattr(page, "page_id", "") or "") if page is not None else ""
                if pid:
                    self._remembered_path_views[vid] = pid
            else:
                self._remembered_path_views.pop(vid, None)
        self.clear_preview(vid)
        self._publish(
            "builtin.slicing.path_selection_stopped",
            {"view_id": vid, "reason": reason_text},
        )
        self.sync_actions()

    def path_tool_active(self, view_id: Optional[str] = None) -> bool:
        if self._canvas is None:
            return False
        if view_id is None:
            view = self.active_view()
            if view is None:
                return False
            view_id = str(getattr(view, "view_id", "") or "")
        try:
            return self._canvas.active_tool(str(view_id)) is self.tool
        except Exception:
            return False

    def toggle_path_tool(self) -> bool:
        if self._canvas is None or self._workspace is None:
            return False
        view = self.active_view()
        if view is None:
            self._toast("warning", "没有聚焦的视图，无法开启折线路径选点。")
            return False
        view_id = str(getattr(view, "view_id", "") or "")
        if self.path_tool_active(view_id):
            try:
                self._canvas.deactivate_tool(view_id, reason="esc")
            except Exception:
                pass
            self.sync_actions()
            return False
        page = self.active_page()
        if page is None or self.source_map_context(page) is None:
            self._toast("warning", "当前页面不支持折线路径选点（需要 XY 二维图）。")
            self.sync_actions()
            return False
        try:
            ok = bool(self._canvas.activate_tool(view_id, TOOL_PATH_SLICE))
        except Exception:
            ok = False
        if not ok:
            self._toast("warning", "无法激活折线路径工具。")
        self.sync_actions()
        return ok

    # ------------------------------------------------------------------ 轴切片
    def _freeze_3d_source(self, source):
        page_id = str(getattr(source, "page_id", "") or "")
        kind = str(getattr(source, "page_kind", "") or "")
        snapshot = None
        if kind in ("builtin:home", "home"):
            # 源页的显示数据就是来源数据（4D 帧/时间聚合由数据服务按页面参数给出）。
            if self._data is not None:
                try:
                    snapshot = self._data.capture_view_data(
                        page_id=page_id, scope="displayed_current"
                    )
                except Exception:
                    snapshot = None
        else:
            # 派生结果页（如 3D 二阶导）：切片必须消费该页当前呈现的结果，而不是底层原始体。
            snapshot = self._source_result_snapshot(page_id)
            if snapshot is None:
                if self._surface_kind_for_page(source) != "3d":
                    return None, None
                # 自定义 / 外部 3D 来源页：显示数据即来源数据，沿用 displayed_current 抓取。
                if self._data is not None:
                    try:
                        snapshot = self._data.capture_view_data(
                            page_id=page_id, scope="displayed_current"
                        )
                    except Exception:
                        snapshot = None
        if snapshot is None or snapshot.kind is not DataKind.VOLUME_3D:
            return None, None
        axes = tuple(getattr(snapshot, "axes", ()) or ())
        if len(axes) < 3:
            return None, None
        source_params = self.params_for(source)
        frozen = {
            "source_page_id": str(getattr(source, "page_id", "") or ""),
            "source_page_kind": str(getattr(source, "page_kind", "") or ""),
            "source_title": str(getattr(source, "title", "") or ""),
        }
        freeze = getattr(self._page_provider(kind), "freeze_volume_params", None)
        if callable(freeze):
            recipe = freeze(source)
            if recipe is not None:
                frozen["volume_recipe"] = recipe
                # 三维派生页的初始时间可能继承自它的来源。
                for key in ("frame_index", "time_range", "time_interval"):
                    if key in recipe:
                        frozen[key] = copy.deepcopy(recipe[key])
        for key in SOURCE_SETTING_KEYS:
            if key in source_params:
                frozen[key] = copy.deepcopy(source_params[key])
        if source_params.get("crop_regions"):
            frozen["crop_regions"] = copy.deepcopy(list(source_params.get("crop_regions") or []))
        if "rotation_deg" in source_params and source_params.get("rotation_deg") is not None:
            try:
                frozen["rotation_deg"] = float(source_params.get("rotation_deg") or 0.0)
            except (TypeError, ValueError):
                pass
        meta = getattr(snapshot, "metadata", {}) or {}
        if "time_range" not in frozen and meta.get("time_range") is not None:
            frozen["time_range"] = list(meta.get("time_range"))
        if (
            "time_range" not in frozen
            and "time_interval" not in frozen
            and meta.get("time_interval") is not None
        ):
            frozen["time_interval"] = list(meta.get("time_interval"))
        if (
            "time_range" not in frozen
            and "time_interval" not in frozen
            and meta.get("frame_index") is not None
        ):
            frozen["frame_index"] = int(meta.get("frame_index"))
        coords = {}
        for index, role in enumerate(("X", "Y", "E")):
            coords[role] = np.asarray(axes[index].values, dtype=np.float64).reshape(-1)
        return frozen, coords

    def create_axis_slice(self, axis_indices, *, source_page=None):
        """从当前 3D 页按方向创建 builtin:axis_integral 切片页（1 或 3 个方向共用冻结来源）。"""
        if self._workspace is None:
            return []
        source = source_page or self.active_page()
        if source is None:
            self._toast("warning", "找不到可用的三维页面，无法生成切片。")
            return []
        try:
            frozen, coords = self._freeze_3d_source(source)
        except ValueError as exc:
            self._toast("warning", str(exc))
            return []
        if frozen is None or coords is None:
            self._toast("warning", "当前显示的不是三维图，请先切到三维图再点这个按钮。")
            return []
        source_params = page_params(source)
        receipts = []
        for raw_index in axis_indices:
            try:
                index = int(raw_index)
            except (TypeError, ValueError):
                continue
            if index not in AXIS_PLANE_NAMES:
                continue
            axis_key = AXIS_KEYS[index]
            try:
                derived = axis_interval_params(coords[axis_key], axis_key)
            except Exception:
                continue
            params = {
                "axis_index": int(index),
                "plane": AXIS_PLANE_NAMES[index].lower(),
                "axis_name": ["X轴", "Y轴", "Z轴"][index],
                "axis_domain": {
                    "minimum": float(derived["minimum"]),
                    "maximum": float(derived["maximum"]),
                },
                "axis_interval": dict(derived["axis_interval"]),
                "low": int(derived["low_index"]),
                "up": int(derived["up_index"]),
                "mid": int(derived["mid_index"]),
                "locked": bool(derived["locked"]),
                "source_page_id": str(getattr(source, "page_id", "") or ""),
                "source_page_kind": str(getattr(source, "page_kind", "") or ""),
                "source_title": str(getattr(source, "title", "") or ""),
                "source_3d": copy.deepcopy(frozen),
            }
            if "display_smoothing" in source_params:
                params["display_smoothing"] = str(source_params["display_smoothing"])
            try:
                receipt = self._workspace.create_page(
                    PAGE_KIND_AXIS_INTEGRAL,
                    source_id=getattr(source, "source_id", None),
                    parent_page_id=str(getattr(source, "page_id", "") or "") or None,
                    params=params,
                    title=f"{AXIS_PLANE_NAMES[index]} 切片",
                    open_view=True,
                    activate=True,
                )
            except Exception:
                self._logger.exception("创建轴切片页面失败")
                continue
            receipts.append(receipt)
        self._publish(
            "builtin.slicing.pages_created",
            {
                "source_page_id": str(getattr(source, "page_id", "") or ""),
                "page_ids": [str(getattr(r, "page_id", "")) for r in receipts if getattr(r, "page_id", None)],
            },
        )
        self.sync_actions()
        return receipts

    def create_axis_slice_from_action(self, axis_index: int):
        receipts = self.create_axis_slice((int(axis_index),))
        if not receipts:
            return None
        return receipts[0]

    def slice_three_directions(self):
        return self.create_axis_slice((2, 1, 0))

    def _surface_kind_for_page(self, page: Any) -> str:
        """解析页面有效渲染面类型：surface_kind_for(page) 优先，回退静态 surface_kind。"""
        if page is None:
            return ""
        kind = str(getattr(page, "page_kind", "") or "")
        if not kind:
            return ""
        getter = getattr(self._ctx, "contributions", None)
        providers = ()
        if callable(getter):
            try:
                providers = getter(EXT_PAGE_TYPES) or ()
            except Exception:
                providers = ()
        for provider in providers:
            if str(getattr(provider, "page_kind", "") or "") != kind:
                continue
            resolver = getattr(provider, "surface_kind_for", None)
            if callable(resolver):
                try:
                    resolved = resolver(page)
                except Exception:
                    resolved = None
                if isinstance(resolved, str) and resolved.strip():
                    return resolved.strip()
            surface = str(getattr(provider, "surface_kind", "") or "").strip()
            if surface == "2d":
                params = self.params_for(page)
                source_view = params.get("source_view")
                if isinstance(source_view, str) and source_view.strip().lower() == "3d":
                    return "3d"
                frozen = params.get("derivative_snapshot")
                if (
                    isinstance(frozen, Mapping)
                    and str(frozen.get("view") or "").strip().lower() == "3d"
                ):
                    return "3d"
            return surface
        return ""

    # ------------------------------------------------------------------ 路径页生成与底条
    def generate_path_slice(
        self,
        *,
        source_page: Any = None,
        nodes: Optional[Sequence[Any]] = None,
        thickness: float = 0.0,
        show_guides: bool = True,
        show_labels: bool = True,
        title: Optional[str] = None,
    ):
        if self._workspace is None:
            return None
        page = source_page if source_page is not None else self.active_page()
        if page is None:
            self._toast("warning", "没有聚焦的页面，无法生成路径切片。")
            return None
        context = self.source_map_context(page)
        if context is None:
            self._toast("warning", "当前页面不支持折线路径切片（需要 XY 二维图）。")
            return None
        params = context["params"]
        if nodes is not None:
            parsed_nodes: List[PathNode] = []
            for idx, item in enumerate(nodes, 1):
                if isinstance(item, PathNode):
                    parsed_nodes.append(item)
                elif isinstance(item, Mapping):
                    px = float(item["x"])
                    py = float(item["y"])
                    lbl = str(item.get("label") or f"P{idx}")
                    parsed_nodes.append(PathNode(px, py, lbl))
                elif isinstance(item, (list, tuple)) and len(item) >= 2:
                    px = float(item[0])
                    py = float(item[1])
                    lbl = str(item[2]) if len(item) >= 3 and item[2] else f"P{idx}"
                    parsed_nodes.append(PathNode(px, py, lbl))
                else:
                    return None
            resolved_nodes = parsed_nodes
        else:
            resolved_nodes = list(draft_nodes(params))
        if len(resolved_nodes) < MIN_PATH_NODES or len(resolved_nodes) > MAX_PATH_NODES:
            self._toast(
                "warning",
                f"无法生成路径切片：节点数必须在 {MIN_PATH_NODES}–{MAX_PATH_NODES} 之间。",
            )
            return None
        for start, end in zip(resolved_nodes, resolved_nodes[1:]):
            if not (math.isfinite(start.x) and math.isfinite(start.y) and math.isfinite(end.x) and math.isfinite(end.y)):
                return None
            if math.hypot(end.x - start.x, end.y - start.y) <= 1e-12:
                self._toast("warning", "无法生成路径切片：至少需要两个位置不同的相邻节点。")
                return None
        nodes = resolved_nodes
        try:
            thickness_val = max(0.0, float(thickness or 0.0))
        except (TypeError, ValueError):
            thickness_val = 0.0
        style_map = params.get("display_style") if isinstance(params.get("display_style"), Mapping) else {}
        raw_levels = style_map.get("levels")
        if isinstance(raw_levels, (list, tuple)) and len(raw_levels) == 3:
            try:
                levels = tuple(float(v) for v in raw_levels)
            except (TypeError, ValueError):
                levels = (0.0, 50.0, 100.0)
        else:
            levels = (0.0, 50.0, 100.0)
        raw_cmap_range = style_map.get("colormap_range")
        if isinstance(raw_cmap_range, (list, tuple)) and len(raw_cmap_range) == 2:
            try:
                cmap_range = (float(raw_cmap_range[0]), float(raw_cmap_range[1]))
            except (TypeError, ValueError):
                cmap_range = (0.0, 1.0)
        else:
            cmap_range = (0.0, 1.0)
        model = PathSliceModel(
            nodes=[PathNode(node.x, node.y, node.label) for node in nodes],
            segments=[
                PathSegmentStyle(
                    thickness=thickness_val,
                    black=levels[0],
                    gray=levels[1],
                    white=levels[2],
                    colormap_start=cmap_range[0],
                    colormap_end=cmap_range[1],
                )
                for _ in range(len(nodes) - 1)
            ],
            show_guides=bool(show_guides),
            show_labels=bool(show_labels),
            selected=[0],
            viewport=None,
        )
        new_params: Dict[str, Any] = {}
        model.write_params(new_params)
        source_3d = params.get("source_3d") if isinstance(params.get("source_3d"), Mapping) else {}
        angle_raw = params.get("rotation_deg")
        if angle_raw is None:
            angle_raw = source_3d.get("rotation_deg", 0.0)
        try:
            effective_angle = float(angle_raw or 0.0)
        except (TypeError, ValueError):
            effective_angle = 0.0
        path_source = {
            "source_page_id": str(getattr(page, "page_id", "") or ""),
            "source_page_kind": str(getattr(page, "page_kind", "") or ""),
            "rotation_angle": effective_angle,
            "rotation_deg": effective_angle,
            "display_e_flip": bool(params.get("e_flipped", False)),
        }
        path_source.update(copy.deepcopy(source_settings(params)))
        if "volume_recipe" in source_3d:
            path_source["volume_recipe"] = copy.deepcopy(source_3d["volume_recipe"])
            path_source["volume_page_kind"] = source_3d.get("source_page_kind")
        elif source_3d.get("source_page_kind"):
            provider = self._page_provider(source_3d["source_page_kind"])
            if callable(getattr(provider, "freeze_volume_params", None)):
                self._toast("warning", "旧切片缺少派生体参数，请重新生成切片。")
                return None
        frozen_regions: List[Any] = []
        for candidate in (source_3d.get("crop_regions"), params.get("crop_regions")):
            for region in candidate or []:
                view = (
                    str(region.get("view") or "")
                    if isinstance(region, Mapping)
                    else str(getattr(region, "view", "") or "")
                )
                if view == "3d":
                    frozen_regions.append(copy.deepcopy(region))
        if frozen_regions:
            path_source["crop_regions"] = frozen_regions
        new_params[PATH_SOURCE_KEY] = path_source
        if "display_smoothing" in params:
            new_params["display_smoothing"] = str(params["display_smoothing"])
        # 生成后退出选点工具并清除选点草稿与临时预览（底条/页面内容已固定）。
        source_page_id = str(getattr(page, "page_id", "") or "")
        source_views = self.view_ids_for_page(source_page_id)
        for view_id in source_views:
            if self._canvas is not None and self.path_tool_active(view_id):
                try:
                    self._canvas.deactivate_tool(view_id, reason="generated")
                except Exception:
                    pass
            self.clear_preview(view_id)
        self.write_path_draft(page, [])
        self._context_cache.pop(source_page_id, None)
        try:
            receipt = self._workspace.create_page(
                PAGE_KIND_PATH_SLICE,
                source_id=getattr(page, "source_id", None),
                parent_page_id=str(getattr(page, "page_id", "") or "") or None,
                params=new_params,
                title=str(title) if title else f"路径切片 {model.path_name()}",
                open_view=True,
                activate=True,
            )
        except Exception:
            self._logger.exception("创建路径切片页面失败")
            return None
        self._publish(
            "builtin.slicing.path_page_created",
            {
                "source_page_id": str(getattr(page, "page_id", "") or ""),
                "page_id": str(getattr(receipt, "page_id", "") or ""),
            },
        )
        self.sync_strip()
        self.sync_actions()
        return receipt

    def write_path_draft(self, page, nodes):
        """经公开工作区契约写回选点草稿，不就地改写页面参数活字典。"""
        page_id = str(getattr(page, "page_id", "") or "")
        payload = [
            node.to_mapping() if hasattr(node, "to_mapping") else dict(node)
            for node in nodes or ()
        ]
        if self._workspace is not None and page_id:
            updater = getattr(self._workspace, "update_page_params", None)
            if callable(updater):
                try:
                    receipt = updater(page_id, {PATH_DRAFT_KEY: payload}, recompute=False)
                    if receipt is not None and bool(getattr(receipt, "ok", False)):
                        latest = None
                        getter = getattr(self._workspace, "get_page", None)
                        if callable(getter):
                            latest = getter(page_id)
                        return latest if latest is not None else page
                except Exception:
                    pass
        return page

    def notify_page_changed(self, page):
        """经公开工作区契约写回页面参数并触发页型提供者重算。"""
        if self._workspace is None or page is None:
            return None
        page_id = str(getattr(page, "page_id", "") or "")
        if not page_id:
            return None
        try:
            updater = getattr(self._workspace, "update_page_params", None)
            if callable(updater):
                return updater(page_id, dict(self.params_for(page)))
            return self._workspace.rename_page(page_id, str(getattr(page, "title", "") or ""))
        except Exception:
            return None

    def _active_path_page(self):
        page = self.active_page()
        if page is None or str(getattr(page, "page_kind", "")) != PAGE_KIND_PATH_SLICE:
            return None, None
        return page, self.params_for(page)

    def update_path_selection(self, selected) -> None:
        page, params = self._active_path_page()
        if page is None:
            return
        model = PathSliceModel.from_params(params)
        previous = set(model.selected)
        model.selected = sorted({
            int(index)
            for index in selected
            if isinstance(index, (int, float)) and 0 <= int(index) < model.segment_count
        })
        added = set(model.selected) - previous
        sample, _cached_model = self.path_provider.latest(str(getattr(page, "page_id", "") or ""))
        if added and sample is not None:
            model.viewport = list(viewport_for_segment(sample, max(added), model.viewport))
        model.write_params(params)
        self.notify_page_changed(page)
        self.sync_strip()

    def update_path_thickness(self, value) -> None:
        page, params = self._active_path_page()
        if page is None:
            return
        model = PathSliceModel.from_params(params)
        model.update_selected(thickness=max(0.0, float(value)))
        model.write_params(params)
        self.notify_page_changed(page)
        self.sync_strip()

    def update_path_viewport_fraction(self, fraction) -> None:
        page, params = self._active_path_page()
        if page is None:
            return
        model = PathSliceModel.from_params(params)
        sample, _cached_model = self.path_provider.latest(str(getattr(page, "page_id", "") or ""))
        if sample is None:
            return
        full = full_viewport(sample)
        current = clamp_viewport(model.viewport, sample)
        width = current[1] - current[0]
        span = full[1] - full[0]
        start = full[0] + float(np.clip(float(fraction), 0.0, 1.0)) * max(span - width, 0.0)
        model.viewport = [float(start), float(start + width)]
        model.write_params(params)
        self.notify_page_changed(page)
        self.sync_strip()

    def set_path_annotations(self, *, show_guides=None, show_labels=None, page=None) -> None:
        if page is None:
            page, params = self._active_path_page()
        else:
            params = self.params_for(page)
        if page is None:
            return
        model = PathSliceModel.from_params(params)
        if show_guides is not None:
            model.show_guides = bool(show_guides)
        if show_labels is not None:
            model.show_labels = bool(show_labels)
        model.write_params(params)
        self.notify_page_changed(page)
        self.sync_strip()

    def attach_strip(self, bar) -> None:
        self._strip = bar
        if bar is None:
            return
        try:
            bar.selection_changed.connect(self.update_path_selection)
            bar.thickness_changed.connect(self.update_path_thickness)
            bar.viewport_start_changed.connect(self.update_path_viewport_fraction)
            bar.layoutChanged.connect(self._on_strip_layout_changed)
            bar.update_theme()
        except Exception:
            pass
        self.sync_strip()

    def _on_strip_layout_changed(self, *_args) -> None:
        return None

    def _ensure_path_sample(self, page):
        page_id = str(getattr(page, "page_id", "") or "")
        sample, model = self.path_provider.latest(page_id)
        if sample is not None and model is not None:
            return sample, model
        try:
            _snapshot, sample, model, _meta = compute_path_model(
                page, self._data, self.path_provider.sampler
            )
        except Exception:
            return None, None
        self.path_provider._samples[page_id] = (sample, model)
        return sample, model

    def sync_strip(self) -> None:
        bar = self._strip
        if bar is None:
            return
        page = self.active_page()
        if page is None or str(getattr(page, "page_kind", "")) != PAGE_KIND_PATH_SLICE:
            try:
                bar.hide()
            except Exception:
                pass
            return
        sample, model = self._ensure_path_sample(page)
        if sample is None or model is None:
            try:
                bar.hide()
            except Exception:
                pass
            return
        lengths = [
            sample.calibration.segment_length(model.nodes[index], model.nodes[index + 1])
            for index in range(model.segment_count)
        ]
        common = common_segment_values(model.segments, model.selected)
        viewport = (
            clamp_viewport(model.viewport, sample)
            if model.viewport is not None
            else full_viewport(sample)
        )
        try:
            bar.set_state(
                names=[node.label for node in model.nodes],
                lengths=lengths,
                selected=model.selected,
                thickness=common.get("thickness"),
                multi_thickness=("thickness" in common and common["thickness"] is None),
                unit=sample.calibration.thickness_unit,
                step=sample.calibration.sample_spacing,
                viewport=viewport,
                full_viewport=full_viewport(sample),
            )
            bar.show()
        except Exception:
            self._logger.exception("路径底条同步失败")

    # ------------------------------------------------------------------ 动作与事件
    def register_action(self, action) -> None:
        if action is not None and action not in self._actions:
            self._actions.append(action)
        self.sync_actions()

    def sync_actions(self) -> None:
        import bandscope.ui.theme as theme

        active = self.path_tool_active()
        for action in list(self._actions):
            try:
                if action.property("slicing_role") == "path_toggle":
                    blocker = action.blockSignals(True)
                    action.setChecked(bool(active))
                    action.blockSignals(blocker)
                    theme.set_button_icon(
                        action,
                        "ic_fluent_bezier_curve_square_regular",
                        16,
                        on_accent=bool(active),
                    )
            except Exception:
                pass

    def _on_context_menu_requested(self, payload=None) -> None:
        self._context_menu = dict(payload) if isinstance(payload, Mapping) else None

    def _on_context_menu_closed(self, payload=None) -> None:
        self._context_menu = None

    @property
    def context_menu_view_id(self) -> str:
        payload = self._context_menu
        if isinstance(payload, Mapping):
            return str(payload.get("view_id") or "")
        return ""

    @property
    def context_menu_page_id(self) -> str:
        payload = self._context_menu
        if isinstance(payload, Mapping):
            return str(payload.get("page_id") or "")
        return ""

    def _on_workspace_focus(self, payload=None) -> None:
        view_id = ""
        page_id = ""
        if isinstance(payload, Mapping):
            view_id = str(payload.get("view_id") or "")
            page_id = str(payload.get("page_id") or "")
        if not view_id:
            view = self.active_view()
            view_id = str(getattr(view, "view_id", "") or "") if view is not None else ""
        if (
            view_id
            and not self.path_tool_active(view_id)
            and view_id in self._remembered_path_views
            and self._canvas is not None
        ):
            remembered_page_id = self._remembered_path_views.pop(view_id, "")
            page = self.page_for_reference(page_id=page_id or None, view_id=view_id)
            current_page_id = str(getattr(page, "page_id", "") or page_id or "")
            if (
                page is not None
                and (not remembered_page_id or current_page_id == remembered_page_id)
                and self.source_map_context(page, view_id=view_id) is not None
            ):
                self._restoring_path_tool = True
                try:
                    self._canvas.activate_tool(view_id, TOOL_PATH_SLICE)
                except Exception:
                    pass
                finally:
                    self._restoring_path_tool = False
        self.sync_strip()
        self.sync_actions()

    def _on_workspace_page_created(self, payload=None) -> None:
        self.sync_strip()
        self.sync_actions()

    def _on_denoise_ancestors_synced(self, payload=None) -> None:
        page_id = str(payload.get("page_id") or "") if isinstance(payload, Mapping) else ""
        if page_id:
            self._context_cache.pop(page_id, None)
        else:
            self._context_cache.clear()
        try:
            self.path_provider.sampler.clear()
        except Exception:
            pass

    def _on_workspace_page_updated(self, payload=None) -> None:
        page = None
        page_id = ""
        if isinstance(payload, dict):
            page = payload.get("page")
            page_id = str(payload.get("page_id") or "")
        if page is None and page_id and self._workspace is not None:
            try:
                page = self._workspace.get_page(page_id)
            except Exception:
                page = None
        if page_id:
            self._context_cache.pop(page_id, None)
        self.sync_strip()
        self.sync_actions()

    def _on_workspace_page_deleted(self, payload=None) -> None:
        page_id = ""
        if isinstance(payload, dict):
            page_id = str(payload.get("page_id") or "")
        if page_id:
            self.path_provider._samples.pop(page_id, None)
            self._context_cache.pop(page_id, None)
            for remembered_vid, pid in list(self._remembered_path_views.items()):
                if pid == page_id:
                    self._remembered_path_views.pop(remembered_vid, None)
            self._publish("builtin.slicing.page_released", {"page_id": page_id})
        self.sync_strip()

    def _on_workspace_view_closed(self, payload=None) -> None:
        view_id = ""
        if isinstance(payload, dict):
            view_id = str(payload.get("view_id") or "")
        if view_id:
            self._preview_layers.pop(view_id, None)
            self._remembered_path_views.pop(view_id, None)
        self.sync_strip()

    def _on_theme_changed(self, payload=None) -> None:
        bar = self._strip
        if bar is not None:
            try:
                bar.update_theme()
            except Exception:
                pass
        for view_id in list(self._preview_layers):
            if self.path_tool_active(view_id):
                try:
                    self.show_preview(view_id)
                except Exception:
                    pass
        for controller in list(self.path_provider._controllers.values()):
            try:
                controller.sync_overlay()
            except Exception:
                pass
        self.sync_actions()

    def deactivate(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.tool.cancel_pending()
        except Exception:
            pass
        for layer in list(self._preview_layers.values()):
            try:
                layer.release()
            except Exception:
                pass
        self._preview_layers.clear()
        self._remembered_path_views.clear()
        for provider in self.providers:
            try:
                provider.clear()
            except Exception:
                pass
        dialog = self._rename_dialog
        self._rename_dialog = None
        if dialog is not None:
            try:
                dialog.close()
                dialog.deleteLater()
            except Exception:
                pass
        self._strip = None
        self._actions = []
        self._context_cache.clear()
        self._published.clear()
