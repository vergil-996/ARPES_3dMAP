# -*- coding: utf-8 -*-
"""``builtin.denoise`` 插件入口：去噪卡片锚点、共享源级管线与 Agent 工具。"""
from __future__ import annotations

from typing import Any, Callable, Dict, Mapping, Optional, Tuple

from PyQt5.QtCore import QObject, pyqtSignal

from bandscope.builtin.denoise.pipeline import (
    PIPELINE_SERVICE_ID,
    DenoiseSourceTransform,
    SourceDenoisePipeline,
)
from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_FOCUS_CHANGED,
    EVENT_WORKSPACE_PAGE_CREATED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EVENT_WORKSPACE_SOURCE_CHANGED,
    EXT_AGENT_TOOLS,
    EXT_SOURCE_TRANSFORMS,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import DENOISE_CARD_ANCHOR, SlotContribution

PLUGIN_ID = "builtin.denoise"
PLUGIN_VERSION = "2.0.0"

#: 去噪卡片锚点与明确支持的相对位置（由 ``core.shell`` 槽位宿主承载）。
DENOISE_CARD_POSITIONS: Tuple[str, ...] = ("before", "after", "inside_footer")


def _resolve_pipeline(ctx: Any) -> Any:
    if ctx is None:
        return None
    try:
        return ctx.get_service(PIPELINE_SERVICE_ID, required=False)
    except Exception:
        return None


def create_denoise_card(parent, ctx):
    from bandscope.builtin.denoise.widgets import DenoiseCard

    return DenoiseCard(parent, pipeline=_resolve_pipeline(ctx))


def make_agent_tools(pipeline: Any) -> Tuple[AgentToolContribution, ...]:
    """构造去噪 Agent 工具贡献（handler 为普通可调用闭包，不携带服务绑定）。"""

    def _healthy() -> bool:
        try:
            return bool(pipeline.health_check())
        except Exception:
            return False

    def apply_handler(payload: Mapping[str, Any]) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        if payload is None:
            body: Dict[str, Any] = {}
        elif isinstance(payload, Mapping):
            body = dict(payload)
        else:
            return {"ok": False, "code": "invalid_params", "message": "工具参数必须是键值映射。"}
        page_id = body.get("page_id")
        if page_id is not None:
            page_id = str(page_id).strip() or None
        if "nodes" in body and body.get("nodes") is not None:
            try:
                pipeline.set_pipeline(body.get("nodes"), page_id=page_id)
            except ValueError as exc:
                return {"ok": False, "code": "invalid_params", "message": str(exc)}
            except Exception as exc:
                return {"ok": False, "code": "stale_instance", "message": str(exc)}
        if bool(body.get("apply", True)):
            try:
                return pipeline.apply_async(
                    allow_skip_missing=bool(body.get("allow_skip_missing", False)),
                    page_id=page_id,
                )
            except Exception as exc:
                return {"ok": False, "code": "stale_instance", "message": str(exc)}
        try:
            return {
                "ok": True,
                "code": "ok",
                "page_id": page_id or pipeline.active_page_id(),
                "status": pipeline.status(page_id=page_id),
                "signature": pipeline.signature(page_id=page_id),
                "execution_record": pipeline.execution_record(page_id=page_id) if hasattr(pipeline, "execution_record") else None,
            }
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}

    def list_methods_handler(payload: Optional[Mapping[str, Any]] = None) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        avail_only = bool(payload.get("available_only", False)) if isinstance(payload, Mapping) else False
        page_dim = payload.get("page_dim") if isinstance(payload, Mapping) else None
        has_4d = bool(payload.get("has_4d", False)) if isinstance(payload, Mapping) else False
        if isinstance(page_dim, str):
            page_dim = page_dim.strip().lower() or None
        try:
            methods = list(
                pipeline.list_methods(
                    available_only=avail_only,
                    page_dim=page_dim,
                    has_4d=has_4d,
                )
            )
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        return {"ok": True, "code": "ok", "methods": methods, "count": len(methods)}

    def state_handler(payload: Optional[Mapping[str, Any]] = None) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        page_id = None
        if isinstance(payload, Mapping) and payload.get("page_id"):
            page_id = str(payload.get("page_id")).strip() or None
        try:
            info = dict(pipeline.info(page_id=page_id))
            nodes = list(pipeline.current_nodes(page_id=page_id)) if hasattr(pipeline, "current_nodes") else []
            methods = list(pipeline.active_methods(page_id=page_id)) if hasattr(pipeline, "active_methods") else []
            ancestors = list(pipeline.ancestor_chain(page_id=page_id)) if hasattr(pipeline, "ancestor_chain") else []
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        info.update(
            {
                "ok": True,
                "code": "ok",
                "nodes": nodes,
                "active_methods": methods,
                "ancestor_chain": ancestors,
            }
        )
        return info

    def update_node_handler(payload: Mapping[str, Any]) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        if not isinstance(payload, Mapping):
            return {"ok": False, "code": "invalid_params", "message": "工具参数必须是键值映射。"}
        page_id = str(payload.get("page_id") or "").strip() or None
        try:
            nodes = [dict(n) for n in pipeline.current_nodes(page_id=page_id)]
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        if not nodes:
            return {"ok": False, "code": "invalid_params", "message": "当前去噪管线没有可修改的节点。"}
        target_idx = None
        if "node_id" in payload and payload.get("node_id") is not None:
            nid = str(payload.get("node_id"))
            for idx, node in enumerate(nodes):
                if str(node.get("id") or "") == nid:
                    target_idx = idx
                    break
        elif "index" in payload and isinstance(payload.get("index"), int) and not isinstance(payload.get("index"), bool):
            idx = int(payload["index"])
            if 0 <= idx < len(nodes):
                target_idx = idx
        if target_idx is None:
            return {"ok": False, "code": "invalid_params", "message": "找不到指定的去噪节点（请检查 index 或 node_id）。"}
        updated = dict(nodes[target_idx])
        merged_params = dict(updated.get("params") or {})
        patch = payload.get("params")
        if patch is not None:
            if not isinstance(patch, Mapping):
                return {"ok": False, "code": "invalid_params", "message": "params 必须是键值映射。"}
            merged_params.update(dict(patch))
        updated["params"] = merged_params
        if "enabled" in payload and payload.get("enabled") is not None:
            updated["enabled"] = bool(payload["enabled"])
        nodes[target_idx] = updated
        try:
            pipeline.set_pipeline(nodes, page_id=page_id)
        except ValueError as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        if bool(payload.get("apply", True)):
            try:
                res = pipeline.apply_async(page_id=page_id)
                if isinstance(res, Mapping):
                    out = dict(res)
                    out["nodes"] = list(pipeline.current_nodes(page_id=page_id))
                    out["updated_index"] = target_idx
                    return out
                return res
            except Exception as exc:
                return {"ok": False, "code": "stale_instance", "message": str(exc)}
        return {
            "ok": True,
            "code": "ok",
            "page_id": page_id or pipeline.active_page_id(),
            "status": pipeline.status(page_id=page_id),
            "signature": pipeline.signature(page_id=page_id),
            "updated_index": target_idx,
            "nodes": list(pipeline.current_nodes(page_id=page_id)),
        }

    return (
        AgentToolContribution(
            tool_id="builtin.denoise.apply_pipeline",
            title="配置并应用页面级去噪流水线",
            description_plain="设置当前聚焦页面（或指定 page_id）的去噪节点列表并提交计算；仅作用于目标页及后续派生子页。",
            handler=apply_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_id": {"type": "string", "description": "可选目标页面 ID；省略时作用于当前聚焦页面。"},
                    "nodes": {
                        "type": "array",
                        "items": {"type": "object", "properties": {
                            "id": {"type": "string"}, "label": {"type": "string"},
                            "method": {"type": "string"}, "method_id": {"type": "string"},
                            "enabled": {"type": "boolean"},
                            "params": {"type": "object", "free": True},
                        }},
                        "description": "去噪节点列表（method_id/label/method 与 params，可选 enabled/id）。",
                    },
                    "apply": {
                        "type": "boolean",
                        "description": "是否立即提交异步计算，默认 true。",
                    },
                    "allow_skip_missing": {
                        "type": "boolean",
                        "description": "存在缺失算法时是否按用户确认跳过该步骤并记录差异，默认 false。",
                    },
                },
                "required": [],
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("把高斯平滑节点加入当前页面去噪流水线并应用",),
        ),
        AgentToolContribution(
            tool_id="builtin.denoise.list_methods",
            title="查询可用去噪算法目录",
            description_plain="返回内置 1D/2D/3D/4D 算法与外部插件贡献的全部去噪方法、适用维度、参数定义与不可用原因。",
            handler=list_methods_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "available_only": {"type": "boolean", "description": "是否只列出当前可用算法，默认 false。"},
                    "page_dim": {"type": "string", "description": "可选按页面维度过滤（'1d'/'2d'/'3d'/'4d'）。"},
                    "has_4d": {"type": "boolean", "description": "当 page_dim='3d' 时是否包含 4D 跨帧算法。"},
                },
                "required": [],
            },
            op_class=AuthorizationClass.READ,
            examples=("列出当前可用的内置和外部去噪算法及其参数",),
        ),
        AgentToolContribution(
            tool_id="builtin.denoise.pipeline_state",
            title="查询去噪流水线状态",
            description_plain="返回当前聚焦页面（或指定 page_id）去噪管线的状态、节点明细（nodes）、激活方法与锁定祖先链。",
            handler=state_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_id": {"type": "string", "description": "可选目标页面 ID；省略时查询当前聚焦页面。"},
                },
                "required": [],
            },
            op_class=AuthorizationClass.READ,
            examples=("查看当前去噪节点与参数",),
        ),
        AgentToolContribution(
            tool_id="builtin.denoise.update_node",
            title="局部修改单个去噪节点参数",
            description_plain="按 index（0 起）或 node_id 仅修改指定去噪节点的部分参数或开关，完整保留其余节点与配置。",
            handler=update_node_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "page_id": {"type": "string", "description": "可选目标页面 ID；省略时作用于当前聚焦页面。"},
                    "index": {"type": "integer", "minimum": 0, "description": "0 起节点序号"},
                    "node_id": {"type": "string", "description": "节点 ID"},
                    "params": {"type": "object", "free": True, "description": "仅需修改的参数键值对"},
                    "enabled": {"type": "boolean", "description": "可选启用开关"},
                    "apply": {"type": "boolean", "description": "是否立即提交异步计算，默认 true"},
                },
                "required": [],
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("只把第 2 个滤波器的窗口长度改为 9 并保留其余配置",),
        ),
    )


class _RefreshBridge(QObject):
    """主线程刷新桥：计算线程完成去噪后排队仅刷新受影响页面对应的视图。"""

    refresh_requested = pyqtSignal(object)

    def __init__(self, callback: Optional[Callable[[Optional[str]], None]] = None) -> None:
        super().__init__()
        self._callback = callback
        self.refresh_requested.connect(self._refresh)

    def _refresh(self, page_id: Any = None) -> None:
        callback = self._callback
        if callback is not None:
            try:
                callback(None if page_id is None else str(page_id))
            except Exception:
                pass


class DenoisePlugin(BandScopePlugin):
    """随附去噪插件：贡献 ``anchor:card.denoise`` 卡片、页面级去噪管线与 Agent 工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._pipeline: Optional[SourceDenoisePipeline] = None
        self._bridge: Optional[_RefreshBridge] = None
        self._disposables: list = []

    @property
    def pipeline(self) -> Optional[SourceDenoisePipeline]:
        return self._pipeline

    def activate(self, ctx: PluginContext) -> None:
        pipeline = SourceDenoisePipeline(ctx, plugin_id=ctx.plugin_id)
        pipeline.register_catalog()
        self._pipeline = pipeline
        self._ctx = ctx
        self._disposables = []
        ctx.register_service(PIPELINE_SERVICE_ID, pipeline, version="2.0")
        ctx.contribute(EXT_SOURCE_TRANSFORMS, DenoiseSourceTransform(pipeline))
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=DENOISE_CARD_ANCHOR,
                slot_id="sidebar.right.cards",
                order=100.0,
                widget_factory=create_denoise_card,
            ),
        )
        for tool in make_agent_tools(pipeline):
            ctx.contribute(EXT_AGENT_TOOLS, tool)
        self._bridge = _RefreshBridge(self._refresh_page_views)

        def _on_pipeline_event(payload: Mapping[str, Any]) -> None:
            bridge = self._bridge
            if bridge is None:
                return
            event = str(payload.get("event") or "")
            if event in ("pipeline_applied", "ancestors_synced") or (
                event == "state_changed" and str(payload.get("state") or "") == "applied"
            ):
                try:
                    bridge.refresh_requested.emit(payload.get("page_id"))
                except RuntimeError:
                    pass

        try:
            pipeline.add_listener(_on_pipeline_event)
        except Exception:
            pass

        def _subscribe(topic: str, handler: Callable[[Mapping[str, Any]], None]) -> None:
            try:
                disp = ctx.subscribe(topic, handler)
                if disp is not None:
                    self._disposables.append(disp)
            except Exception:
                pass

        def _on_focus_changed(payload: Mapping[str, Any]) -> None:
            if self._pipeline is None:
                return
            pid = payload.get("page_id") if isinstance(payload, Mapping) else None
            self._pipeline.set_active_page(str(pid) if pid else None)

        def _on_page_created(payload: Mapping[str, Any]) -> None:
            if self._pipeline is None or not isinstance(payload, Mapping):
                return
            pid = payload.get("page_id")
            if pid:
                self._pipeline.register_page_lineage(str(pid))

        def _on_page_deleted(payload: Mapping[str, Any]) -> None:
            if self._pipeline is None or not isinstance(payload, Mapping):
                return
            pid = payload.get("page_id")
            if pid:
                self._pipeline.on_page_deleted(str(pid))

        def _on_source_changed(_payload: Mapping[str, Any]) -> None:
            if self._pipeline is None:
                return
            ws = ctx.get_service(CORE_WORKSPACE, required=False)
            active_pid = None
            if ws is not None:
                try:
                    view = ws.active_view()
                    if view is not None and getattr(view, "page_id", None):
                        active_pid = str(view.page_id)
                except Exception:
                    pass
            self._pipeline.set_active_page(active_pid)

        _subscribe(EVENT_WORKSPACE_FOCUS_CHANGED, _on_focus_changed)
        _subscribe(EVENT_WORKSPACE_PAGE_CREATED, _on_page_created)
        _subscribe(EVENT_WORKSPACE_PAGE_DELETED, _on_page_deleted)
        _subscribe(EVENT_WORKSPACE_SOURCE_CHANGED, _on_source_changed)

        # 激活时若工作区已有页面与焦点，立即同步初始焦点与血缘
        try:
            ws = ctx.get_service(CORE_WORKSPACE, required=False)
            if ws is not None:
                for page in ws.list_pages() or ():
                    pid = getattr(page, "page_id", None)
                    if pid:
                        pipeline.register_page_lineage(str(pid))
                view = ws.active_view()
                if view is not None and getattr(view, "page_id", None):
                    pipeline.set_active_page(str(view.page_id))
        except Exception:
            pass

    def _refresh_page_views(self, page_id: Optional[str] = None) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        try:
            canvas = ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            canvas = None
        if canvas is None:
            return
        target_views = []
        if page_id:
            try:
                ws = ctx.get_service(CORE_WORKSPACE, required=False)
            except Exception:
                ws = None
            if ws is not None:
                try:
                    for view in ws.list_views() or ():
                        if str(getattr(view, "page_id", "") or "") == str(page_id):
                            vid = str(getattr(view, "view_id", "") or "")
                            if vid:
                                target_views.append(vid)
                except Exception:
                    pass
                # 工作区存在且指定了 page_id：只刷新绑定该页的视图（绝不误刷其他页）
                for view_id in target_views:
                    try:
                        canvas.refresh_view(view_id)
                    except Exception:
                        pass
                return
        # 无工作区或未指定 page_id（向后兼容旧单测）
        try:
            views = tuple(canvas.attached_views())
        except Exception:
            return
        for view_id in views:
            try:
                canvas.refresh_view(str(view_id))
            except Exception:
                pass

    def deactivate(self) -> None:
        pipeline = self._pipeline
        self._pipeline = None
        self._ctx = None
        bridge = self._bridge
        self._bridge = None
        disposables = list(self._disposables)
        self._disposables = []
        for disp in disposables:
            try:
                dispose = getattr(disp, "dispose", None)
                if callable(dispose):
                    dispose()
                elif callable(disp):
                    disp()
            except Exception:
                pass
        if bridge is not None:
            try:
                bridge.deleteLater()
            except Exception:
                pass
        if pipeline is not None:
            try:
                pipeline.close()
            except Exception:
                pass

    def export_state(self) -> Optional[Dict[str, Any]]:
        pipeline = self._pipeline
        if pipeline is None:
            return {"schema_version": 1, "nodes": []}
        return pipeline.state_snapshot()

    def restore_state(self, state: Mapping[str, Any]) -> None:
        pipeline = self._pipeline
        if pipeline is None or not isinstance(state, Mapping):
            return
        pipeline.restore_state(state)


__all__ = [
    "DENOISE_CARD_POSITIONS",
    "DenoisePlugin",
    "PLUGIN_ID",
    "create_denoise_card",
    "make_agent_tools",
]
