# -*- coding: utf-8 -*-
"""显示底栏区间绑定器：把 ``anchor:bottom.timeline`` / ``anchor:bottom.axis_interval``
接到活动页的页型提供者可选协议 ``interval_binding(page, axes, *, kind)``。

只经 ``PluginContext.contributions(EXT_PAGE_TYPES)`` 注册表查找提供者，不写任何
业务页型字面量分派；来源缺失、提供者缺失、未实现协议或返回 ``None`` 时安全降级为
禁用底栏。预览写回 ``recompute=False`` 后请求画布刷新，提交写回 ``recompute=True``；
写回期间设置重入保护，避免自己触发的 ``workspace.page_updated`` 回灌底栏。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional, Tuple

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_PAGE_UPDATED,
    EXT_PAGE_TYPES,
)
from bandscope.core.interval_binding import IntervalBinding


class IntervalBinder:
    """把已登记的底栏实例绑定到当前活动页的区间模型。"""

    def __init__(self, ctx: Any, service: Any) -> None:
        self._ctx = ctx
        self._service = service
        self._disposed = False
        self._writing = 0
        self._applying = 0
        self._records: Dict[int, Dict[str, Any]] = {}
        self._last_preview: Dict[Tuple[str, str], Dict[str, Any]] = {}

    # ------------------------------------------------------------------ 生命周期
    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._records.clear()
        self._last_preview.clear()

    # ------------------------------------------------------------------ 服务查询
    def _service_handle(self, service_id: str) -> Any:
        ctx = self._ctx
        if ctx is None:
            return None
        try:
            return ctx.get_service(service_id, required=False)
        except Exception:
            return None

    def _workspace(self) -> Any:
        return self._service_handle(CORE_WORKSPACE)

    def _data(self) -> Any:
        return self._service_handle(CORE_DATA)

    def _canvas(self) -> Any:
        return self._service_handle(CORE_CANVAS)

    def _internal_write_active(self) -> bool:
        service = self._service
        if service is None:
            return False
        try:
            return bool(service.in_param_write)
        except Exception:
            return False

    # ------------------------------------------------------------------ 页面与提供者
    def _active_page(self) -> Any:
        workspace = self._workspace()
        if workspace is None:
            return None
        page = None
        try:
            page = workspace.active_page()
        except Exception:
            page = None
        if page is not None:
            return page
        try:
            view = workspace.active_view()
            page_id = getattr(view, "page_id", None) if view is not None else None
            if page_id:
                return workspace.get_page(str(page_id))
        except Exception:
            pass
        return None

    def _page_by_id(self, page_id: str) -> Any:
        workspace = self._workspace()
        if workspace is None or not page_id:
            return None
        try:
            return workspace.get_page(str(page_id))
        except Exception:
            return None

    def _view_id_for_page(self, page_id: str) -> str:
        workspace = self._workspace()
        if workspace is None or not page_id:
            return ""
        pid = str(page_id)
        try:
            view = workspace.active_view()
            if view is not None and str(getattr(view, "page_id", "") or "") == pid:
                return str(getattr(view, "view_id", "") or "")
        except Exception:
            pass
        try:
            for view in workspace.list_views() or ():
                if str(getattr(view, "page_id", "") or "") == pid:
                    return str(getattr(view, "view_id", "") or "")
        except Exception:
            pass
        return ""

    def _provider_for(self, page: Any) -> Any:
        ctx = self._ctx
        if ctx is None or page is None:
            return None
        page_kind = str(getattr(page, "page_kind", "") or "")
        if not page_kind:
            return None
        try:
            contributions = ctx.contributions(EXT_PAGE_TYPES) or ()
        except Exception:
            return None
        for item in contributions:
            if str(getattr(item, "page_kind", "") or "") == page_kind:
                return item
        return None

    def _axes_for(self, page: Any) -> Optional[Tuple[Any, ...]]:
        source_id = getattr(page, "source_id", None)
        if not source_id:
            return None
        data = self._data()
        if data is None:
            return None
        try:
            axes = data.list_axes(str(source_id))
        except Exception:
            return None
        if axes is None:
            return None
        try:
            return tuple(axes)
        except TypeError:
            return None

    def _resolve_binding(self, page: Any, kind: str) -> Optional[IntervalBinding]:
        if page is None:
            return None
        provider = self._provider_for(page)
        if provider is None:
            return None
        resolver = getattr(provider, "interval_binding", None)
        if not callable(resolver):
            return None
        axes = self._axes_for(page)
        if axes is None:
            return None
        try:
            binding = resolver(page, axes, kind=kind)
        except Exception:
            return None
        if binding is None:
            return None
        if str(getattr(binding, "kind", kind) or "") != str(kind):
            return None
        if getattr(binding, "space", None) is None or getattr(binding, "interval", None) is None:
            return None
        if not callable(getattr(binding, "write", None)):
            return None
        return binding

    # ------------------------------------------------------------------ 底栏登记
    def bar_registered(self, kind: str, widget: Any) -> None:
        if self._disposed or widget is None:
            return
        key = id(widget)
        record = self._records.get(key)
        if record is None:
            record = {
                "widget": widget,
                "kind": str(kind or ""),
                "binding": None,
                "page_id": "",
                "view_id": "",
                "connected": False,
            }
            self._records[key] = record
            self._connect_record(record)
        self._apply_record(record, self._active_page(), self._resolve_binding)

    def bar_unregistered(self, kind: str, widget: Any) -> None:
        if widget is None:
            return
        key = id(widget)
        record = self._records.pop(key, None)
        if record is not None:
            page_id = str(record.get("page_id") or "")
            if page_id:
                self._last_preview.pop((page_id, str(record.get("kind") or "")), None)

    def _connect_record(self, record: Dict[str, Any]) -> None:
        if record.get("connected"):
            return
        widget = record["widget"]

        def _preview(*_args: Any, _widget: Any = widget) -> None:
            self._on_preview(_widget)

        def _commit(*_args: Any, _widget: Any = widget) -> None:
            self._on_commit(_widget)

        def _lock(*_args: Any, _widget: Any = widget) -> None:
            self._on_lock_changed(_widget)

        try:
            signal = getattr(widget, "interval_changed", None)
            if signal is not None:
                signal.connect(_preview)
            signal = getattr(widget, "interval_committed", None)
            if signal is not None:
                signal.connect(_commit)
            signal = getattr(widget, "frame_changed", None)
            if signal is not None:
                signal.connect(_preview)
            signal = getattr(widget, "lock_changed", None)
            if signal is not None:
                signal.connect(_lock)
            controller = getattr(widget, "time_controller", None)
            lock_signal = getattr(controller, "lockChanged", None) if controller is not None else None
            if lock_signal is not None:
                lock_signal.connect(_lock)
            record["connected"] = True
        except Exception:
            record["connected"] = False

    # ------------------------------------------------------------------ 事件
    def refresh(self) -> None:
        if self._disposed:
            return
        self._apply_all(self._active_page())

    def _on_focus_changed(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._disposed:
            return
        self._apply_all(self._active_page())

    def _on_page_updated(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._disposed or self._writing or self._applying or self._internal_write_active():
            return
        body = payload if isinstance(payload, Mapping) else {}
        active = self._active_page()
        if active is None:
            self._apply_all(None)
            return
        active_id = str(getattr(active, "page_id", "") or "")
        payload_id = str(body.get("page_id") or "")
        if payload_id and active_id and payload_id != active_id:
            return
        page = body.get("page")
        if page is None or str(getattr(page, "page_id", "") or "") != active_id:
            page = self._page_by_id(payload_id or active_id) or active
        self._apply_all(page)

    def _on_page_deleted(self, payload: Optional[Mapping[str, Any]] = None) -> None:
        if self._disposed or self._writing or self._applying:
            return
        self._apply_all(self._active_page())

    # ------------------------------------------------------------------ 同步控件
    def _apply_all(self, page: Any) -> None:
        if self._disposed:
            return
        records = list(self._records.values())
        if not records:
            return
        bindings: Dict[str, Optional[IntervalBinding]] = {}
        if page is not None:
            for kind in {str(record.get("kind") or "") for record in records}:
                bindings[kind] = self._resolve_binding(page, kind)
        for record in records:
            kind = str(record.get("kind") or "")
            self._apply_record(record, page, bindings.get(kind) if page is not None else None)

    def _apply_record(
        self,
        record: Dict[str, Any],
        page: Any,
        binding: Any,
    ) -> None:
        if callable(binding):
            # bar_registered 传入解析函数：按本记录 kind 解析当前页。
            binding = binding(page, str(record.get("kind") or "")) if page is not None else None
        widget = record.get("widget")
        kind = str(record.get("kind") or "")
        page_id = str(getattr(page, "page_id", "") or "") if page is not None else ""
        if widget is None:
            return
        self._applying += 1
        try:
            if page is None or binding is None:
                record["binding"] = None
                record["page_id"] = page_id
                record["view_id"] = ""
                if page_id:
                    self._last_preview.pop((page_id, kind), None)
                try:
                    widget.bind_page(page_id)
                    widget.sync(None, None, False)
                except Exception:
                    pass
                return
            view_id = self._view_id_for_page(page_id)
            try:
                widget.bind_page(page_id)
                widget.sync(binding.space, binding.interval, bool(getattr(binding, "editable", True)))
            except Exception:
                record["binding"] = None
                record["page_id"] = page_id
                record["view_id"] = ""
                try:
                    widget.sync(None, None, False)
                except Exception:
                    pass
                return
            record["binding"] = binding
            record["page_id"] = page_id
            record["view_id"] = view_id
            self._last_preview.pop((page_id, kind), None)
        finally:
            self._applying -= 1

    # ------------------------------------------------------------------ 信号写回
    def _on_preview(self, widget: Any) -> None:
        if self._disposed or self._writing or self._applying or self._internal_write_active():
            return
        self._write_from_widget(widget, recompute=False, refresh=True, dedupe=True)

    def _on_commit(self, widget: Any) -> None:
        if self._disposed or self._writing or self._applying or self._internal_write_active():
            return
        self._write_from_widget(widget, recompute=True, refresh=False, dedupe=False)

    def _on_lock_changed(self, widget: Any) -> None:
        if self._disposed or self._writing or self._applying or self._internal_write_active():
            return
        self._write_from_widget(widget, recompute=False, refresh=False, dedupe=False)

    @staticmethod
    def _widget_interval(widget: Any) -> Any:
        try:
            interval = getattr(widget, "interval", None)
        except Exception:
            interval = None
        if interval is not None:
            return interval
        for attr in ("controller", "time_controller"):
            controller = getattr(widget, attr, None)
            if controller is not None:
                try:
                    interval = getattr(controller, "interval", None)
                except Exception:
                    interval = None
                if interval is not None:
                    return interval
        return None

    def _write_from_widget(self, widget: Any, *, recompute: bool, refresh: bool, dedupe: bool) -> None:
        if widget is None:
            return
        record = self._records.get(id(widget))
        if record is None:
            return
        binding = record.get("binding")
        page_id = str(record.get("page_id") or "")
        kind = str(record.get("kind") or "")
        if binding is None or not page_id:
            return
        interval = self._widget_interval(widget)
        if interval is None:
            return
        try:
            params = binding.write(interval)
        except Exception:
            return
        if not isinstance(params, Mapping):
            return
        params_dict = copy.deepcopy(dict(params))
        key = (page_id, kind)
        if dedupe and self._last_preview.get(key) == params_dict:
            return
        workspace = self._workspace()
        updater = getattr(workspace, "update_page_params", None) if workspace is not None else None
        if not callable(updater):
            return
        service = self._service
        begin = getattr(service, "begin_param_write", None)
        end = getattr(service, "end_param_write", None)
        self._writing += 1
        if callable(begin):
            begin()
        try:
            try:
                receipt = updater(page_id, params_dict, recompute=bool(recompute))
            except Exception:
                return
            if not bool(getattr(receipt, "ok", True)):
                return
            if dedupe:
                self._last_preview[key] = params_dict
            elif recompute:
                self._last_preview.pop(key, None)
            if refresh:
                self._refresh_views(
                    page_id,
                    str(record.get("view_id") or ""),
                    kind=kind,
                    quality="preview",
                )
            elif recompute:
                # 提交写回 recompute=True 后画布已按最终参数出一次精确帧；
                # 再显式发一次 exact 请求（画布按事件令牌去重，不重复渲染）。
                self._refresh_views(
                    page_id,
                    str(record.get("view_id") or ""),
                    kind=kind,
                    quality="exact",
                )
        finally:
            if callable(end):
                end()
            self._writing -= 1

    def _refresh_views(
        self,
        page_id: str,
        preferred_view_id: str = "",
        *,
        kind: str = "",
        quality: str = "preview",
    ) -> None:
        canvas = self._canvas()
        if canvas is None:
            return
        view_ids = []
        if preferred_view_id:
            view_ids.append(preferred_view_id)
        workspace = self._workspace()
        if workspace is not None:
            try:
                for view in workspace.list_views() or ():
                    if str(getattr(view, "page_id", "") or "") == str(page_id):
                        vid = str(getattr(view, "view_id", "") or "")
                        if vid and vid not in view_ids:
                            view_ids.append(vid)
            except Exception:
                pass
        source_id = None
        if workspace is not None:
            try:
                page = workspace.get_page(str(page_id))
                raw_source = getattr(page, "source_id", None) if page is not None else None
                source_id = str(raw_source) if raw_source else None
            except Exception:
                source_id = None
        requester = getattr(canvas, "request_refresh", None)
        if callable(requester) and view_ids:
            if quality == "exact":
                cause = "timeline_commit" if kind == "time" else "axis_interval"
            else:
                cause = "timeline_drag" if kind == "time" else "axis_interval"
            dispatched = True
            for index, vid in enumerate(view_ids):
                try:
                    result = requester(
                        str(vid),
                        cause=cause,
                        quality="preview" if quality != "exact" else "exact",
                        page_id=str(page_id),
                        source_id=source_id,
                        display_only=False,
                    )
                except Exception:
                    result = None
                if index == 0 and isinstance(result, Mapping) and result.get("ok") is False:
                    dispatched = False
                    break
            if dispatched:
                return
        if quality == "exact":
            # 旧画布/未授权：提交的页面更新事件（recompute=True）负责刷新。
            return
        refresher = getattr(canvas, "refresh_view", None)
        if not callable(refresher):
            return
        for vid in view_ids:
            try:
                refresher(vid)
            except Exception:
                pass


__all__ = ["IntervalBinder"]
