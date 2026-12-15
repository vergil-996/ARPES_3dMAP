# -*- coding: utf-8 -*-
"""builtin.persistence 插件入口：注册 core.persistence、右键配方菜单与命令。"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_PERSISTENCE,
    CORE_SHELL,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EXT_AGENT_TOOLS,
    EXT_UI_SLOTS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution

from .service import COMMAND_LOAD_RECIPE, COMMAND_SAVE_RECIPE, PersistenceService

PLUGIN_ID = "builtin.persistence"
PLUGIN_VERSION = "2.0.0"

SLOT_SAVE_RECIPE = "builtin.persistence:menu_save_recipe"
SLOT_LOAD_RECIPE = "builtin.persistence:menu_load_recipe"


def _resolve_service(ctx: Any) -> Any:
    try:
        return ctx.get_service(CORE_PERSISTENCE, required=False)
    except Exception:
        return None


def _resolve_shell(ctx: Any) -> Any:
    try:
        return ctx.get_service(CORE_SHELL, required=False)
    except Exception:
        return None


def _run_save_recipe(ctx: Any) -> None:
    try:
        from PyQt5.QtWidgets import QFileDialog
    except Exception:
        return
    path, _selected = QFileDialog.getSaveFileName(
        None,
        "保存视图配方",
        "",
        "BandScope 视图复现文件 (*.bsview.json);;JSON 文件 (*.json)",
    )
    if not path:
        return
    shell = _resolve_shell(ctx)
    if shell is not None:
        try:
            shell.execute_command(COMMAND_SAVE_RECIPE, target_path=str(path))
            return
        except Exception:
            pass
    service = _resolve_service(ctx)
    if service is not None:
        try:
            service.save_recipe(str(path))
        except Exception:
            pass


def _run_load_recipe(ctx: Any) -> None:
    try:
        from PyQt5.QtWidgets import QFileDialog
    except Exception:
        return
    path, _selected = QFileDialog.getOpenFileName(
        None,
        "载入视图配方",
        "",
        "BandScope 视图复现文件 (*.bsview.json *.json);;所有文件 (*)",
    )
    if not path:
        return
    shell = _resolve_shell(ctx)
    if shell is not None:
        try:
            shell.execute_command(COMMAND_LOAD_RECIPE, source_path=str(path))
            return
        except Exception:
            pass
    service = _resolve_service(ctx)
    if service is not None:
        try:
            service.load_recipe(str(path))
        except Exception:
            pass


def save_recipe_menu_action(ctx: PluginContext):
    """模块级工厂：右键配方菜单「保存视图配方…」。"""
    from PyQt5.QtWidgets import QAction

    action = QAction("保存视图配方…")
    action.setObjectName(SLOT_SAVE_RECIPE)
    action.triggered.connect(lambda _checked=False, _ctx=ctx: _run_save_recipe(_ctx))
    return action


def load_recipe_menu_action(ctx: PluginContext):
    """模块级工厂：右键配方菜单「载入视图配方…」。"""
    from PyQt5.QtWidgets import QAction

    action = QAction("载入视图配方…")
    action.setObjectName(SLOT_LOAD_RECIPE)
    action.triggered.connect(lambda _checked=False, _ctx=ctx: _run_load_recipe(_ctx))
    return action


class PersistencePlugin(BandScopePlugin):
    """随附配方持久化插件。"""

    def __init__(self) -> None:
        self._ctx: Optional[PluginContext] = None
        self._service: Optional[PersistenceService] = None
        self._command_disposables: Dict[str, Any] = {}

    @property
    def service(self) -> Optional[PersistenceService]:
        return self._service

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        service = PersistenceService(ctx)
        self._service = service
        ctx.register_service(CORE_PERSISTENCE, service, version=SERVICE_CONTRACT_VERSION)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_SAVE_RECIPE,
                slot_id="canvas.context_menu",
                anchor=AnchorSpec(relative_to="anchor:ctx.recipe", position="after"),
                order=10.0,
                action_factory=save_recipe_menu_action,
            ),
        )
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_LOAD_RECIPE,
                slot_id="canvas.context_menu",
                anchor=AnchorSpec(relative_to="anchor:ctx.recipe", position="after"),
                order=20.0,
                action_factory=load_recipe_menu_action,
            ),
        )
        ctx.contribute(
            EXT_AGENT_TOOLS,
            AgentToolContribution(
                tool_id="builtin.persistence:save_recipe",
                title="保存视图配方",
                description_plain="把当前工作区的页面、来源与视口保存为 Schema 8 视图配方文件；缺插件页面无损写回原始载荷。",
                command_id=COMMAND_SAVE_RECIPE,
                parameters_schema={
                    "type": "object",
                    "properties": {"target_path": {"type": "string", "description": "配方文件路径"}},
                    "required": ["target_path"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("把当前视图配方保存到 recipes/demo.bsview.json",),
            ),
        )
        ctx.contribute(
            EXT_AGENT_TOOLS,
            AgentToolContribution(
                tool_id="builtin.persistence:load_recipe",
                title="载入视图配方",
                description_plain="读取并迁移 Schema 1–7 或 8 视图配方，经外壳命令恢复数据源并重建页面；缺失插件页显示只读占位。",
                command_id=COMMAND_LOAD_RECIPE,
                parameters_schema={
                    "type": "object",
                    "properties": {"source_path": {"type": "string", "description": "配方文件路径"}},
                    "required": ["source_path"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.PROJECT_EDIT,
                examples=("载入 recipes/demo.bsview.json",),
            ),
        )
        self._ensure_commands()
        ctx.subscribe(EVENT_KERNEL_PLUGIN_ACTIVATED, self._on_kernel_event)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_RELOADED, self._on_kernel_event)
        ctx.subscribe(EVENT_KERNEL_PLUGIN_DEACTIVATED, self._on_plugin_deactivated)
        # 自身激活/热重载时扫描工作区已有页面，重建缺失插件占位页型与视图挂载。
        service.on_plugin_activated({"plugin_id": PLUGIN_ID})

    def _on_kernel_event(self, payload: Any = None) -> None:
        self._ensure_commands()
        service = self._service
        if service is None:
            return
        if isinstance(payload, Mapping):
            plugin_id = str(payload.get("plugin_id") or "")
            if plugin_id:
                service.on_plugin_activated(payload)

    def _on_plugin_deactivated(self, payload: Any = None) -> None:
        service = self._service
        if service is not None:
            service.on_plugin_deactivated(payload)

    def _ensure_commands(self) -> None:
        ctx, service = self._ctx, self._service
        if ctx is None or service is None:
            return
        shell = _resolve_shell(ctx)
        if shell is None:
            return

        def _save_recipe(target_path=None, **_kwargs):
            return service.save_recipe(target_path)

        def _load_recipe(source_path=None, **_kwargs):
            if source_path is None or not str(source_path).strip():
                from bandscope.contracts.persistence import PersistenceReceipt
                from bandscope.contracts.errors import ErrorCode

                return PersistenceReceipt(
                    ok=False,
                    code=ErrorCode.INVALID_PARAMS.value,
                    message="load_recipe 需要 source_path 参数。",
                )
            return service.load_recipe(str(source_path))

        for command_id, title, handler in (
            (COMMAND_SAVE_RECIPE, "保存视图配方", _save_recipe),
            (COMMAND_LOAD_RECIPE, "载入视图配方", _load_recipe),
        ):
            existing = self._command_disposables.pop(command_id, None)
            if existing is not None:
                try:
                    existing.release()
                except Exception:
                    pass
            try:
                disposable = shell.register_command(command_id, title, handler)
            except Exception:
                continue
            try:
                ctx.track(disposable)
            except Exception:
                pass
            self._command_disposables[command_id] = disposable

    def deactivate(self) -> None:
        for disposable in list(self._command_disposables.values()):
            try:
                disposable.release()
            except Exception:
                pass
        self._command_disposables.clear()
        service = self._service
        self._service = None
        self._ctx = None
        if service is not None:
            service.dispose()

    def export_state(self) -> Optional[Dict[str, Any]]:
        return {"schema_version": 1}

    def restore_state(self, state: Mapping[str, Any]) -> None:
        return None


__all__ = [
    "COMMAND_LOAD_RECIPE",
    "COMMAND_SAVE_RECIPE",
    "PLUGIN_ID",
    "PLUGIN_VERSION",
    "PersistencePlugin",
    "SLOT_LOAD_RECIPE",
    "SLOT_SAVE_RECIPE",
    "load_recipe_menu_action",
    "save_recipe_menu_action",
]
