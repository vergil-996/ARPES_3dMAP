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
                return pipeline.apply_async()
            except Exception as exc:
                return {"ok": False, "code": "stale_instance", "message": str(exc)}
        try:
            return {
                "ok": True,
                "code": "ok",
                "status": pipeline.status(),
                "signature": pipeline.signature(),
            }
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}

    def state_handler(_payload: Optional[Mapping[str, Any]] = None) -> Any:
        if not _healthy():
            return {"ok": False, "code": "stale_instance", "message": "去噪管线服务已停用。"}
        try:
            info = dict(pipeline.info())
        except Exception as exc:
            return {"ok": False, "code": "stale_instance", "message": str(exc)}
        info.update({"ok": True, "code": "ok"})
        return info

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
                        "items": {"type": "object"},
                        "description": "去噪节点列表（label/method 与 params，可选 enabled/id）。",
                    },
                    "apply": {
                        "type": "boolean",
                        "description": "是否立即提交异步计算，默认 true。",
                    },
                },
                "required": [],
            },
            op_class=AuthorizationClass.PROJECT_EDIT,
            examples=("把高斯平滑节点加入源级去噪流水线并应用",),
        ),
        AgentToolContribution(
            tool_id="builtin.denoise.pipeline_state",
            title="查询去噪流水线状态",
            description_plain="返回共享源级去噪管线的当前状态、签名、缓存数量与结果形状。",
            handler=state_handler,
            parameters_schema={"type": "object", "properties": {}, "required": []},
            op_class=AuthorizationClass.READ,
            examples=("查看去噪是否已应用",),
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
