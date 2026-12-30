# -*- coding: utf-8 -*-
"""builtin.persistence 插件入口：注册 core.persistence、右键配方菜单与命令。"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Optional, Sequence, Tuple

from bandscope.contracts.agent import AgentToolContribution, AuthorizationClass
from bandscope.contracts.plugin import BandScopePlugin, PluginContext
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_PERSISTENCE,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_KERNEL_PLUGIN_ACTIVATED,
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
    EVENT_KERNEL_PLUGIN_RELOADED,
    EVENT_WORKSPACE_PAGE_DELETED,
    EXT_AGENT_TOOLS,
    EXT_UI_SLOTS,
    EXT_VOLUME_DISPLAY_HOOKS,
    SERVICE_CONTRACT_VERSION,
)
from bandscope.contracts.ui import AnchorSpec, SlotContribution, VisibilityPredicate

from .service import COMMAND_LOAD_RECIPE, COMMAND_SAVE_RECIPE, PersistenceService

PLUGIN_ID = "builtin.persistence"
PLUGIN_VERSION = "2.0.0"

SLOT_SAVE_RECIPE = "builtin.persistence:menu_save_recipe"
SLOT_SAVE_SOURCE_RECIPE = "builtin.persistence:menu_save_source_recipe"
SLOT_LOAD_RECIPE = "builtin.persistence:menu_load_recipe"
SLOT_RECOMPUTE_RESTORED_EFFECT = "builtin.persistence:menu_recompute_restored_effect"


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


def _show_feedback(
    ctx: Any,
    ok: bool,
    message: str,
    placeholder_page_ids: Sequence[str] = (),
) -> None:
    """向用户展示保存/载入结果：优先外壳 toast，缺外壳时回退消息框。"""
    text = str(message or "").strip()
    placeholders = tuple(str(item) for item in (placeholder_page_ids or ()))
    if ok and placeholders:
        suffix = f"（{len(placeholders)} 个缺失插件占位页，页面记录已无损保留）"
        if suffix not in text:
            text = (text or "视图配方已载入。") + suffix
    level = "success"
    if not ok:
        level = "error"
    elif placeholders:
        level = "warning"
    shell = _resolve_shell(ctx)
    if shell is not None:
        try:
            shell.show_toast(level, text or ("操作成功。" if ok else "操作失败。"))
            return
        except Exception:
            pass
    try:
        from PyQt5.QtWidgets import QApplication, QMessageBox

        if QApplication.instance() is not None:
            box = QMessageBox.information if ok else QMessageBox.warning
            box(None, "视图复现", text or ("操作成功。" if ok else "操作失败。"))
    except Exception:
        pass


def _choose_save_path(parent: Any = None, *, title: str = "保存视图配方") -> str:
    try:
        from bandscope.ui.file_dialogs import RememberingFileDialog
    except Exception:
        return ""
    path, _selected = RememberingFileDialog.getSaveFileName(
        parent,
        title,
        "",
        "BandScope 视图复现文件 (*.bsview.json);;JSON 文件 (*.json)",
    )
    text = str(path or "").strip()
    if not text:
        return ""
    lowered = text.lower()
    if not lowered.endswith(".bsview.json") and not lowered.endswith(".json"):
        text += ".bsview.json"
    return text


def _choose_load_path(parent: Any = None) -> str:
    try:
        from bandscope.ui.file_dialogs import RememberingFileDialog
    except Exception:
        return ""
    path, _selected = RememberingFileDialog.getOpenFileName(
        parent,
        "载入视图配方",
        "",
        "BandScope 视图复现文件 (*.bsview.json);;JSON 文件 (*.json);;所有文件 (*)",
    )
    return str(path or "").strip()


def _prompt_relocate_source(info: Mapping[str, Any], parent: Any = None) -> Optional[str]:
    """交互式重定位原始数据源；离屏自动化环境不弹模态框，直接返回 None。"""
    try:
        from PyQt5.QtWidgets import QApplication

        app = QApplication.instance()
        if app is None:
            return None
        if str(app.platformName() or "").lower() in ("offscreen", "minimal"):
            return None
        from bandscope.ui.file_dialogs import RememberingFileDialog

        label = str(info.get("display_name") or info.get("file_name") or info.get("source_id") or "")
        caption = "定位复用的原始数据"
        if label:
            caption = f"{caption}：{label}"
        path, _selected = RememberingFileDialog.getOpenFileName(
            parent,
            caption,
            "",
            "数据文件 (*.npz *.mat);;NumPy 数据 (*.npz);;MATLAB 数据 (*.mat);;所有文件 (*)",
        )
        text = str(path or "").strip()
        return text or None
    except Exception:
        return None


def _receipt_fields(command_receipt: Any) -> Tuple[bool, str, str, Tuple[str, ...], Optional[str]]:
    """从外壳 CommandReceipt/PersistenceReceipt 中提取统一结果字段。"""
    if command_receipt is None:
        return False, "command_failed", "命令未返回回执。", (), None
    if not bool(getattr(command_receipt, "ok", False)):
        code = str(getattr(command_receipt, "code", "") or "command_failed")
        message = str(getattr(command_receipt, "message", "") or "").strip()
        if code == "unknown_command":
            message = "持久化命令不可用：持久化插件可能尚未激活。"
        return False, code, message or "命令执行失败。", (), None
    result = getattr(command_receipt, "result", None)
    if result is None:
        return False, "invalid_result", "命令未返回结果回执。", (), None
    ok = bool(getattr(result, "ok", False))
    code = str(getattr(result, "code", "") or ("ok" if ok else "failed"))
    message = str(getattr(result, "message", "") or "").strip()
    placeholders = tuple(
        str(item) for item in (getattr(result, "placeholder_page_ids", ()) or ())
    )
    path = getattr(result, "path", None)
    return ok, code, message, placeholders, path


def _run_save_recipe(
    ctx: Any,
    *,
    dialog: Optional[Any] = None,
    feedback: Optional[Any] = None,
) -> Optional[Tuple[bool, str]]:
    path = ""
    try:
        path = str((dialog() if callable(dialog) else _choose_save_path()) or "").strip()
    except Exception as exc:
        message = f"无法打开保存对话框：{exc}"
        (feedback or (lambda ok, text, ids=(): _show_feedback(ctx, ok, text, ids)))(False, message)
        return False, message
    if not path:
        return None
    lowered = path.lower()
    if not lowered.endswith(".bsview.json") and not lowered.endswith(".json"):
        path += ".bsview.json"
    notify = feedback or (lambda ok, text, ids=(): _show_feedback(ctx, ok, text, ids))
    shell = _resolve_shell(ctx)
    if shell is not None:
        try:
            command_receipt = shell.execute_command(COMMAND_SAVE_RECIPE, target_path=str(path))
        except Exception as exc:
            message = f"保存视图配方失败：{exc}"
            notify(False, message)
            return False, message
        ok, code, message, placeholders, _written = _receipt_fields(command_receipt)
    else:
        service = _resolve_service(ctx)
        if service is None:
            message = "保存视图配方失败：持久化服务不可用。"
            notify(False, message)
            return False, message
        try:
            result = service.save_recipe(str(path))
        except Exception as exc:
            message = f"保存视图配方失败：{exc}"
            notify(False, message)
            return False, message
        ok = bool(getattr(result, "ok", False))
        code = str(getattr(result, "code", "") or ("ok" if ok else "failed"))
        message = str(getattr(result, "message", "") or "").strip()
        placeholders = tuple(getattr(result, "placeholder_page_ids", ()) or ())
    if ok:
        notify(True, message or "视图配方已保存。", placeholders)
        return True, message
    failure = message or f"保存视图配方失败（{code}）"
    notify(False, failure)
    return False, failure


def _run_load_recipe(
    ctx: Any,
    *,
    dialog: Optional[Any] = None,
    feedback: Optional[Any] = None,
    relocate_paths: Optional[Mapping[str, Any]] = None,
) -> Optional[Tuple[bool, str]]:
    path = ""
    try:
        path = str((dialog() if callable(dialog) else _choose_load_path()) or "").strip()
    except Exception as exc:
        message = f"无法打开载入对话框：{exc}"
        (feedback or (lambda ok, text, ids=(): _show_feedback(ctx, ok, text, ids)))(False, message)
        return False, message
    if not path:
        return None
    notify = feedback or (lambda ok, text, ids=(): _show_feedback(ctx, ok, text, ids))
    shell = _resolve_shell(ctx)
    if shell is not None:
        try:
            kwargs: Dict[str, Any] = {"source_path": str(path)}
            if relocate_paths is not None:
                kwargs["relocate_paths"] = dict(relocate_paths)
            command_receipt = shell.execute_command(COMMAND_LOAD_RECIPE, **kwargs)
        except Exception as exc:
            message = f"载入视图配方失败：{exc}"
            notify(False, message)
            return False, message
        ok, code, message, placeholders, _loaded = _receipt_fields(command_receipt)
    else:
        service = _resolve_service(ctx)
        if service is None:
            message = "载入视图配方失败：持久化服务不可用。"
            notify(False, message)
            return False, message
        try:
            result = service.load_recipe(
                str(path),
                relocate=lambda info: (
                    str(relocate_paths.get(str(info.get("source_id")) or ""))
                    if isinstance(relocate_paths, Mapping)
                    and relocate_paths.get(str(info.get("source_id")) or "")
                    else _prompt_relocate_source(info)
                ),
            )
        except Exception as exc:
            message = f"载入视图配方失败：{exc}"
            notify(False, message)
            return False, message
        ok = bool(getattr(result, "ok", False))
        code = str(getattr(result, "code", "") or ("ok" if ok else "failed"))
        message = str(getattr(result, "message", "") or "").strip()
        placeholders = tuple(getattr(result, "placeholder_page_ids", ()) or ())
    if ok:
        notify(True, message or "视图配方已载入。", placeholders)
        return True, message
    failure = message or f"载入视图配方失败（{code}）"
    notify(False, failure)
    return False, failure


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


def _has_restored_effect(context: Any) -> bool:
    params = getattr(context, "page_params", None)
    return bool(isinstance(params, Mapping) and params.get("_restored_effect"))


_CONTEXT_MENU_PAGE_BY_PLUGIN: Dict[int, str] = {}


def recompute_restored_effect_menu_action(ctx: PluginContext):
    """1.x `_append_recipe_actions`：仅 3D 复现冻结效果页显示「使用当前插件重新计算效果」。"""
    from PyQt5.QtWidgets import QAction

    workspace = None
    try:
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
    except Exception:
        pass
    page = None
    menu_page_id = _CONTEXT_MENU_PAGE_BY_PLUGIN.get(id(ctx), "")
    if menu_page_id and workspace is not None:
        try:
            page = workspace.get_page(menu_page_id)
        except Exception:
            page = None
    if page is None and workspace is not None:
        try:
            page = workspace.active_page()
        except Exception:
            page = None
    provenance = getattr(page, "provenance", None) if page is not None else None
    params = provenance.get("params") if isinstance(provenance, Mapping) else None
    if not (isinstance(params, Mapping) and params.get("_restored_effect")):
        return None
    has_hooks = False
    try:
        has_hooks = bool(tuple(ctx.contributions(EXT_VOLUME_DISPLAY_HOOKS) or ()))
    except Exception:
        has_hooks = False
    action = QAction("使用当前插件重新计算效果")
    action.setObjectName(SLOT_RECOMPUTE_RESTORED_EFFECT)
    action.setEnabled(has_hooks)
    page_id = str(getattr(page, "page_id", "") or "")

    def _release(_checked: bool = False, _ctx: Any = ctx, _page_id: str = page_id) -> None:
        ws = None
        try:
            ws = _ctx.get_service(CORE_WORKSPACE, required=False)
        except Exception:
            ws = None
        if ws is None or not _page_id:
            return
        try:
            ws.update_page_params(_page_id, {"_restored_effect": None}, recompute=True)
        except Exception:
            pass

    action.triggered.connect(_release)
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

    def _source_recipe_action(self, ctx: PluginContext):
        """Only an explicit page-tree action can select all pages of one source."""
        from PyQt5.QtWidgets import QAction

        service = self._service
        workspace = ctx.get_service(CORE_WORKSPACE, required=False)
        if service is None or workspace is None:
            return None
        sid = workspace.active_source_id()
        source = next((s for s in workspace.list_sources() if s.source_id == sid), None)
        if not sid or source is None:
            return None
        page_ids = tuple(p.page_id for p in workspace.list_pages(sid))
        if not page_ids:
            return None
        scope = (sid, source.data_generation, page_ids)
        label = source.display_name or "当前数据源"
        title = f"保存「{label}」全部 {len(page_ids)} 页的配方"
        action = QAction(title.replace("&", "&&") + "…")
        action.setObjectName(SLOT_SAVE_SOURCE_RECIPE)
        action.setToolTip("包含该数据源的后台页面、已打开视图、空槽和放大状态。载入时追加到现有工作区。")

        def save(_checked=False):
            path = _choose_save_path(title=title)
            if not path:
                return
            receipt = service._save_document(path, source_scope=scope)
            _show_feedback(ctx, receipt.ok, receipt.message, receipt.placeholder_page_ids)

        action.triggered.connect(save)
        return action

    def activate(self, ctx: PluginContext) -> None:
        self._ctx = ctx
        service = PersistenceService(ctx)
        self._service = service
        ctx.register_service(CORE_PERSISTENCE, service, version=SERVICE_CONTRACT_VERSION)
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_SAVE_SOURCE_RECIPE,
                slot_id="page_tree.context_menu",
                action_factory=self._source_recipe_action,
            ),
        )
        # 1.x：视图右键菜单不常驻保存/载入配方；仅在 3D 复现冻结效果页显示重算入口。
        ctx.contribute(
            EXT_UI_SLOTS,
            SlotContribution(
                item_id=SLOT_RECOMPUTE_RESTORED_EFFECT,
                slot_id="canvas.context_menu",
                anchor=AnchorSpec(relative_to="anchor:ctx.recipe", position="after"),
                order=10.0,
                when=VisibilityPredicate(view_kinds=("3d",), predicate=_has_restored_effect),
                action_factory=recompute_restored_effect_menu_action,
            ),
        )
        ctx.contribute(
            EXT_AGENT_TOOLS,
            AgentToolContribution(
                tool_id="builtin.persistence:save_recipe",
                title="保存视图配方",
                description_plain="保存指定单页及其祖先、来源和相关视口的 Schema 8 配方。其他同级页面不包含在内。"
                                  "整组保存请在页面树右键选择保存该数据源全部页面的配方。",
                command_id=COMMAND_SAVE_RECIPE,
                parameters_schema={
                    "type": "object",
                    "properties": {
                        "target_path": {"type": "string", "minLength": 1,
                                        "description": "配方文件名，如 demo.bsview.json。对话中只填文件名。"},
                        "page_id": {"type": "string", "minLength": 1, "description": "获准保存的目标页面 ID"},
                    },
                    "required": ["target_path", "page_id"],
                    "additionalProperties": False,
                },
                op_class=AuthorizationClass.EXPORT,
                examples=("把选中页面的配方保存到 demo.bsview.json",),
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
        ctx.subscribe(EVENT_WORKSPACE_PAGE_DELETED, service.on_page_deleted)
        ctx.subscribe("builtin.canvas.context_menu_requested", self._on_context_menu_requested)
        ctx.subscribe("builtin.canvas.context_menu_closed", self._on_context_menu_closed)
        # 自身激活/热重载时扫描工作区已有页面，重建缺失插件占位页型与视图挂载。
        service.on_plugin_activated({"plugin_id": PLUGIN_ID})

    def _on_context_menu_requested(self, payload: Any = None) -> None:
        ctx = self._ctx
        if ctx is None:
            return
        if isinstance(payload, Mapping) and payload.get("page_id"):
            _CONTEXT_MENU_PAGE_BY_PLUGIN[id(ctx)] = str(payload.get("page_id") or "")
        else:
            _CONTEXT_MENU_PAGE_BY_PLUGIN.pop(id(ctx), None)

    def _on_context_menu_closed(self, payload: Any = None) -> None:
        ctx = self._ctx
        if ctx is not None:
            _CONTEXT_MENU_PAGE_BY_PLUGIN.pop(id(ctx), None)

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

        def _save_recipe(target_path=None, page_id=None, publication=None, **_kwargs):
            return service.save_recipe(
                target_path,
                **{
                    "page_id": page_id,
                    "publication": publication,
                },
            )

        def _load_recipe(source_path=None, relocate_paths=None, **_kwargs):
            if source_path is None or not str(source_path).strip():
                from bandscope.contracts.persistence import PersistenceReceipt
                from bandscope.contracts.errors import ErrorCode

                return PersistenceReceipt(
                    ok=False,
                    code=ErrorCode.INVALID_PARAMS.value,
                    message="load_recipe 需要 source_path 参数。",
                )

            def _relocate(info):
                if isinstance(relocate_paths, Mapping):
                    for key in (
                        info.get("source_id"),
                        info.get("content_id"),
                        info.get("file_name"),
                    ):
                        if not key:
                            continue
                        value = relocate_paths.get(str(key))
                        if isinstance(value, str) and value.strip():
                            return value.strip()
                return _prompt_relocate_source(info)

            return service.load_recipe(str(source_path), relocate=_relocate)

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
        if self._ctx is not None:
            _CONTEXT_MENU_PAGE_BY_PLUGIN.pop(id(self._ctx), None)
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
    "SLOT_RECOMPUTE_RESTORED_EFFECT",
    "SLOT_SAVE_RECIPE",
    "SLOT_SAVE_SOURCE_RECIPE",
    "load_recipe_menu_action",
    "recompute_restored_effect_menu_action",
    "save_recipe_menu_action",
]
