# -*- coding: utf-8 -*-
"""缺失插件占位页：只读展示原始页型、所属插件与参数摘要。

占位页型由 builtin.persistence 经 ext.page_types 动态贡献，page_kind 与缺失页型
完全相同；页面记录保留原始 page_kind / params / provenance，绝不修改页面或调用
数据服务写方法，也不声明任何导出格式。
"""
from __future__ import annotations

import copy
from typing import Any, Dict, Mapping, Optional

from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.persistence import MissingPluginPlaceholder

from .codec import (
    MISSING_ENVELOPE_KEY,
    envelope_to_dict,
    missing_meta,
    stable_digest,
    strip_reserved_params,
    stored_envelope_dict,
)


def _payload_digest_from_page(page: Any, params: Mapping[str, Any]) -> str:
    stored = stored_envelope_dict(params)
    if isinstance(stored, Mapping) and isinstance(stored.get("payload"), Mapping):
        return stable_digest(stored["payload"])
    return stable_digest(strip_reserved_params(params))


def _summary_text(payload: Mapping[str, Any]) -> str:
    if not isinstance(payload, Mapping) or not payload:
        return "（空）"
    keys = sorted(str(key) for key in payload)[:12]
    suffix = "…" if len(payload) > len(keys) else ""
    return ", ".join(keys) + suffix


class MissingPluginPlaceholderView:
    """只读占位页控制器：展示缺失插件信息，不修改页面记录与数据。"""

    def __init__(self, view_id: str, page: Any, parent_widget: Any, ctx: Any, provider: "MissingPluginPlaceholderProvider") -> None:
        self.view_id = str(view_id)
        self.page = page
        self._ctx = ctx
        self._provider = provider
        self.disposed = 0
        self._widget = None
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        params = params if isinstance(params, Mapping) else {}
        stored = stored_envelope_dict(params) or {}
        payload = stored.get("payload") if isinstance(stored.get("payload"), Mapping) else strip_reserved_params(params)
        self.payload_digest = _payload_digest_from_page(page, params)
        page_kind = str(getattr(page, "page_kind", "") or provider.page_kind)
        owner = str(
            stored.get("owner_plugin_id")
            or getattr(page, "owner_plugin_id", "")
            or provider.owner_plugin_id
            or ""
        )
        required_version = str(
            stored.get("plugin_version") or provider.required_version or ""
        )
        page_id = str(stored.get("page_id") or getattr(page, "page_id", "") or "")
        message = (
            f"缺少提供页面类型“{page_kind}”的插件"
            + (f"（{owner}）" if owner else "")
            + "。页面记录与原始参数已无损保留，请前往插件管理安装或启用对应插件。"
        )
        self.placeholder = MissingPluginPlaceholder(
            page_id=page_id,
            page_kind=page_kind,
            owner_plugin_id=owner,
            required_version=required_version,
            payload_digest=self.payload_digest,
            message=message,
        )
        self.summary = _summary_text(payload)
        self._build_widget(parent_widget)

    def _build_widget(self, parent_widget: Any) -> None:
        try:
            from PyQt5.QtWidgets import QLabel, QVBoxLayout, QWidget
        except Exception:
            self._widget = None
            return
        parent = parent_widget if isinstance(parent_widget, QWidget) else None
        widget = QWidget(parent)
        widget.setObjectName("missing_plugin_placeholder_widget")
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(18, 18, 18, 18)
        layout.setSpacing(6)
        title = QLabel("缺失插件占位页", widget)
        title.setObjectName("missing_plugin_placeholder_title")
        layout.addWidget(title)
        kind_label = QLabel(f"原始页面类型：{self.placeholder.page_kind}", widget)
        kind_label.setObjectName("missing_plugin_placeholder_kind")
        layout.addWidget(kind_label)
        owner_label = QLabel(
            f"所属插件：{self.placeholder.owner_plugin_id or '未知'}"
            + (
                f"（需要版本 {self.placeholder.required_version}）"
                if self.placeholder.required_version
                else ""
            ),
            widget,
        )
        owner_label.setObjectName("missing_plugin_placeholder_owner")
        layout.addWidget(owner_label)
        digest_label = QLabel(f"原始载荷摘要：{self.placeholder.payload_digest}", widget)
        digest_label.setObjectName("missing_plugin_placeholder_digest")
        layout.addWidget(digest_label)
        summary_label = QLabel(f"参数摘要：{self.summary}", widget)
        summary_label.setObjectName("missing_plugin_placeholder_summary")
        layout.addWidget(summary_label)
        message_label = QLabel(self.placeholder.message, widget)
        message_label.setObjectName("missing_plugin_placeholder_message")
        message_label.setWordWrap(True)
        layout.addWidget(message_label)
        widget.setProperty("readonly_placeholder", True)
        self._widget = widget

    def widget(self) -> Any:
        return self._widget

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return None

    def restore_view_state(self, state: Mapping[str, Any]) -> None:
        return None

    def dispose(self) -> None:
        if self.disposed:
            return
        self.disposed += 1
        widget = self._widget
        self._widget = None
        if widget is not None:
            try:
                widget.hide()
                widget.setParent(None)
                widget.deleteLater()
            except RuntimeError:
                pass

    # 可选钩子（画布按 hasattr 探测）
    def on_theme_changed(self, theme: str) -> None:
        return None

    def on_view_focus_changed(self, focused: bool) -> None:
        return None

    def on_page_updated(self, page: Any) -> None:
        if page is not None:
            self.page = page


class MissingPluginPlaceholderProvider:
    """ext.page_types 动态占位页型提供者；只读且不声明任何导出格式。"""

    def __init__(
        self,
        page_kind: str,
        *,
        owner_plugin_id: str = "",
        required_version: str = "",
        ctx: Any = None,
    ) -> None:
        self.page_kind = str(page_kind)
        self.display_name = f"缺失插件占位：{self.page_kind}"
        self.requires_source = False
        self.can_duplicate = False
        self.surface_kind = "custom_widget"
        self.export_formats: tuple = ()
        self.owner_plugin_id = str(owner_plugin_id or "")
        self.required_version = str(required_version or "")
        self.is_missing_plugin_placeholder = True
        self._ctx = ctx
        self.controllers: list = []

    def update_metadata(self, owner_plugin_id: str = "", required_version: str = "") -> None:
        if owner_plugin_id and not self.owner_plugin_id:
            self.owner_plugin_id = str(owner_plugin_id)
        if required_version and not self.required_version:
            self.required_version = str(required_version)

    def create_initial_params(self, init_args: Mapping[str, Any], ctx: Any) -> Dict[str, Any]:
        params = copy.deepcopy(dict(init_args.get("params") or {}))
        if not isinstance(params.get(MISSING_ENVELOPE_KEY), Mapping):
            clean = strip_reserved_params(params)
            envelope = {
                "page_id": str(init_args.get("page_id") or ""),
                "parent_page_id": init_args.get("parent_page_id"),
                "page_kind": str(init_args.get("page_kind") or self.page_kind),
                "owner_plugin_id": self.owner_plugin_id,
                "plugin_version": self.required_version,
                "plugin_schema_version": 1,
                "title": str(init_args.get("title") or ""),
                "display_state": {},
                "payload": copy.deepcopy(clean),
                "provenance": {},
            }
            params = copy.deepcopy(clean)
            params[MISSING_ENVELOPE_KEY] = {
                "envelope": envelope,
                "payload_digest": stable_digest(clean),
            }
        return params

    def compute_render_model(self, page: Any, data: Any, cancel: Any) -> Any:
        # 占位页只读：绝不访问数据服务或修改页面记录。
        return None

    def create_view_controller(self, view_id: str, page: Any, parent_widget: Any, ctx: Any) -> MissingPluginPlaceholderView:
        controller = MissingPluginPlaceholderView(view_id, page, parent_widget, ctx, self)
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page: Any) -> Dict[str, Any]:
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        return copy.deepcopy(dict(params)) if isinstance(params, Mapping) else {}

    def deserialize_page(self, payload: Mapping[str, Any], schema_version: int) -> Dict[str, Any]:
        params = copy.deepcopy(dict(payload or {}))
        if not isinstance(params.get(MISSING_ENVELOPE_KEY), Mapping):
            envelope = {
                "page_id": "",
                "parent_page_id": None,
                "page_kind": self.page_kind,
                "owner_plugin_id": self.owner_plugin_id,
                "plugin_version": self.required_version,
                "plugin_schema_version": int(schema_version or 1),
                "title": "",
                "display_state": {},
                "payload": copy.deepcopy(params),
                "provenance": {},
            }
            params[MISSING_ENVELOPE_KEY] = {"envelope": envelope}
        return params

    def export_payload(self, page: Any, format_id: str, data: Any) -> Any:
        raise ContractError(
            ErrorCode.UNSUPPORTED_FORMAT,
            f"缺失插件占位页不支持导出：{format_id!r}",
        )


__all__ = ["MissingPluginPlaceholderProvider", "MissingPluginPlaceholderView"]
