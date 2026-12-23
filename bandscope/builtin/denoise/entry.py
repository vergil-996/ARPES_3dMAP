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
        if "nodes" in body and body.get("nodes") is not None:
            try:
                pipeline.set_pipeline(body.get("nodes"))
            except ValueError as exc:
                return {"ok": False, "code": "invalid_params", "message": str(exc)}
            except Exception as exc:
                return {"ok": False, "code": "stale_instance", "message": str(exc)}
        if bool(body.get("apply", True)):
            try:
                return pipeline.apply_async(
                    allow_skip_missing=bool(body.get("allow_skip_missing", False))
                )
            except Exception as exc:
                return {"ok": False, "code": "stale_instance", "message": str(exc)}
        try:
            return {
                "ok": True,
                "code": "ok",
                "status": pipeline.status(),
                "signature": pipeline.signature(),
                "execution_record": pipeline.execution_record() if hasattr(pipeline, "execution_record") else None,
            }
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}

    def list_methods_handler(payload: Optional[Mapping[str, Any]] = None) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        avail_only = bool(payload.get("available_only", False)) if isinstance(payload, Mapping) else False
        try:
            methods = list(pipeline.list_methods(available_only=avail_only))
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        return {"ok": True, "code": "ok", "methods": methods, "count": len(methods)}

    def state_handler(_payload: Optional[Mapping[str, Any]] = None) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        try:
            info = dict(pipeline.info())
            nodes = list(pipeline.current_nodes()) if hasattr(pipeline, "current_nodes") else []
            methods = list(pipeline.active_methods()) if hasattr(pipeline, "active_methods") else []
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        info.update({"ok": True, "code": "ok", "nodes": nodes, "active_methods": methods})
        return info

    def update_node_handler(payload: Mapping[str, Any]) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        if not isinstance(payload, Mapping):
            return {"ok": False, "code": "invalid_params", "message": "工具参数必须是键值映射。"}
        try:
            nodes = [dict(n) for n in pipeline.current_nodes()]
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
            pipeline.set_pipeline(nodes)
        except ValueError as exc:
            return {"ok": False, "code": "invalid_params", "message": str(exc)}
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        if bool(payload.get("apply", True)):
            try:
                res = pipeline.apply_async()
                if isinstance(res, Mapping):
                    out = dict(res)
                    out["nodes"] = list(pipeline.current_nodes())
                    out["updated_index"] = target_idx
                    return out
                return res
            except Exception as exc:
                return {"ok": False, "code": "stale_instance", "message": str(exc)}
        return {
            "ok": True,
            "code": "ok",
            "status": pipeline.status(),
            "signature": pipeline.signature(),
            "updated_index": target_idx,
            "nodes": list(pipeline.current_nodes()),
        }

    return (
        AgentToolContribution(
            tool_id="builtin.denoise.apply_pipeline",
            title="配置并应用源级去噪流水线",
            description_plain="设置共享的源级去噪节点列表并提交异步计算；结果返回只读数组供全部派生页复用。",
            handler=apply_handler,
            parameters_schema={
                "type": "object",
                "properties": {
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
            examples=("把高斯平滑节点加入源级去噪流水线并应用",),
        ),
        AgentToolContribution(
            tool_id="builtin.denoise.list_methods",
            title="查询可用去噪算法目录",
            description_plain="返回内置六种算法与外部插件贡献的全部去噪方法、提供者、适用维度、参数定义与不可用原因。",
            handler=list_methods_handler,
            parameters_schema={
                "type": "object",
                "properties": {
                    "available_only": {"type": "boolean", "description": "是否只列出当前可用算法，默认 false。"},
                },
                "required": [],
            },
            op_class=AuthorizationClass.READ,
            examples=("列出当前可用的内置和外部去噪算法及其参数",),
        ),
        AgentToolContribution(
            tool_id="builtin.denoise.pipeline_state",
            title="查询去噪流水线状态",
            description_plain="返回共享源级去噪管线的当前状态、节点明细（nodes）、激活方法、签名与结果形状。",
            handler=state_handler,
            parameters_schema={"type": "object", "properties": {}, "required": []},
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
    """主线程刷新桥：计算线程完成去噪后排队刷新所有已挂载视图。"""

    refresh_requested = pyqtSignal()

    def __init__(self, callback: Optional[Callable[[], None]] = None) -> None:
        super().__init__()
        self._callback = callback
        self.refresh_requested.connect(self._refresh)

    def _refresh(self) -> None:
        callback = self._callback
        if callback is not None:
            try:
                callback()
            except Exception:
                pass


class DenoisePlugin(BandScopePlugin):
    """随附去噪插件：贡献 ``anchor:card.denoise`` 卡片、共享管线服务与 Agent 工具。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._pipeline: Optional[SourceDenoisePipeline] = None
        self._bridge: Optional[_RefreshBridge] = None

    @property
    def pipeline(self) -> Optional[SourceDenoisePipeline]:
        return self._pipeline

    def activate(self, ctx: PluginContext) -> None:
        pipeline = SourceDenoisePipeline(ctx, plugin_id=ctx.plugin_id)
        pipeline.register_catalog()
        self._pipeline = pipeline
        self._ctx = ctx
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
        self._bridge = _RefreshBridge(self._refresh_attached_views)

        def _on_pipeline_event(payload: Mapping[str, Any]) -> None:
            bridge = self._bridge
            if bridge is None:
                return
            event = str(payload.get("event") or "")
            if event == "pipeline_applied" or (
                event == "state_changed" and str(payload.get("state") or "") == "applied"
            ):
                try:
                    bridge.refresh_requested.emit()
                except RuntimeError:
                    pass

        try:
            pipeline.add_listener(_on_pipeline_event)
        except Exception:
            pass

    def _refresh_attached_views(self) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        try:
            canvas = ctx.get_service(CORE_CANVAS, required=False)
        except Exception:
            canvas = None
        if canvas is None:
            return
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
