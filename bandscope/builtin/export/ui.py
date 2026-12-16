# -*- coding: utf-8 -*-
"""builtin.export 的界面入口与轻量导出面板（全部懒导入 Qt）。"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Mapping, Optional

from bandscope.contracts.services import CORE_EXPORT, CORE_PERSISTENCE, CORE_SHELL, CORE_WORKSPACE

SLOT_EXPORT_TOOLBAR = "builtin.export:toolbar_export"
SLOT_BLENDER_TOOLBAR = "builtin.export:toolbar_blender"
SLOT_TOOL_EXPORT = "builtin.export:floating_export"
SLOT_MENU_EXPORT = "builtin.export:context_export"
SLOT_LOAD_BLENDER_RECIPE = "builtin.export:context_load_blender_recipe"


def _resolve(ctx: Any, service_id: str) -> Any:
    try:
        return ctx.get_service(service_id, required=False)
    except Exception:
        return None


def _active_page_id(ctx: Any) -> str:
    workspace = _resolve(ctx, CORE_WORKSPACE)
    if workspace is None:
        return ""
    try:
        page = workspace.active_page()
    except Exception:
        page = None
    return str(getattr(page, "page_id", "") or "") if page is not None else ""


def _formats_for(ctx: Any, page_id: str) -> List[str]:
    service = _resolve(ctx, CORE_EXPORT)
    if service is None or not page_id:
        return []
    try:
        return [str(item) for item in (service.list_formats(page_id) or ())]
    except Exception:
        return []


def _run_export_dialog(ctx: Any, page_id: str = "", format_id: str = "") -> None:
    try:
        from PyQt5.QtWidgets import QFileDialog
    except Exception:
        return
    page_id = page_id or _active_page_id(ctx)
    if not page_id:
        _toast(ctx, "warning", "当前没有活动页面可导出。")
        return
    formats = _formats_for(ctx, page_id)
    if not formats:
        _toast(ctx, "warning", "当前页面类型未声明导出格式。")
        return
    fmt = format_id or formats[0]
    if fmt not in formats:
        _toast(ctx, "warning", f"当前页面不支持导出格式：{fmt}")
        return
    suffix = "." + fmt.lower()
    path, _selected = QFileDialog.getSaveFileName(
        None,
        "导出当前页面",
        "",
        f"导出文件 (*{suffix});;所有文件 (*)",
    )
    if not path:
        return
    if not os.path.splitext(path)[1]:
        path = path + suffix
    shell = _resolve(ctx, CORE_SHELL)
    if shell is not None:
        try:
            command = shell.execute_command(
                "builtin.export:export_page",
                page_id=page_id,
                format_id=fmt,
                target_path=str(path),
                overwrite=False,
            )
            receipt = getattr(command, "result", command)
            if command is not None and hasattr(command, "ok") and not bool(getattr(command, "ok", False)):
                _toast(ctx, "error", str(getattr(command, "message", "") or "导出失败。"))
            elif receipt is not None and not bool(getattr(receipt, "ok", False)):
                _toast(ctx, "error", str(getattr(receipt, "message", "") or "导出失败。"))
            else:
                _toast(ctx, "info", str(getattr(receipt, "message", "") or "导出完成。"))
            return
        except Exception:
            pass
    service = _resolve(ctx, CORE_EXPORT)
    if service is not None:
        try:
            receipt = service.export_page(page_id, fmt, str(path))
            _toast(ctx, "info" if getattr(receipt, "ok", False) else "error", str(getattr(receipt, "message", "")))
        except Exception:
            pass


def _toast(ctx: Any, level: str, message: str) -> None:
    shell = _resolve(ctx, CORE_SHELL)
    if shell is not None:
        try:
            shell.show_toast(level, message)
        except Exception:
            pass


def _populate_export_menu(button: Any, ctx: Any) -> Any:
    from PyQt5.QtWidgets import QMenu

    menu = QMenu(button)
    page_id = _active_page_id(ctx)
    formats = _formats_for(ctx, page_id)
    if not formats:
        action = menu.addAction("当前页面不支持导出")
        action.setEnabled(False)
        return menu
    for fmt in formats:
        action = menu.addAction(f"导出为 {fmt.upper()}…")
        action.triggered.connect(
            lambda _checked=False, _ctx=ctx, _pid=page_id, _fmt=fmt: _run_export_dialog(_ctx, _pid, _fmt)
        )
    return menu


def export_toolbar_widget(parent: Any, ctx: Any) -> Any:
    """模块级工厂：顶栏 anchor:tb.export 导出按钮。"""
    from PyQt5.QtWidgets import QToolButton, QWidget

    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName("export_toolbar_button")
    button.setText("导出")
    button.setToolTip("导出当前页面（表格 / 出版图 / Blender）")
    button.setPopupMode(QToolButton.InstantPopup)
    button.setMenu(_populate_export_menu(button, ctx))
    return button


def blender_toolbar_widget(parent: Any, ctx: Any) -> Any:
    """模块级工厂：顶栏 anchor:tb.blender Blender 入口按钮。"""
    from PyQt5.QtWidgets import QToolButton, QWidget

    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName("blender_toolbar_button")
    button.setText("Blender")
    button.setToolTip("Blender 工程导出（Schema 7–13 兼容）")
    button.clicked.connect(
        lambda _checked=False, _ctx=ctx, _button=button: _open_blender_dialog(_ctx, _button)
    )
    return button


def _show_blender_dialog(dialog: Any) -> Any:
    show_export = getattr(dialog, "show_export", None)
    try:
        if callable(show_export):
            show_export()
        else:
            dialog.show()
    except Exception:
        pass
    return dialog


def _open_blender_dialog(ctx: Any, button: Any = None) -> Any:
    from .blender_project_dialog import BlenderProjectDialog

    dialog = getattr(button, "_blender_dialog", None) if button is not None else None
    if dialog is None:
        parent = None
        if button is not None:
            try:
                parent = button.window()
            except Exception:
                parent = None
        dialog = BlenderProjectDialog(ctx, parent)
        if button is not None:
            button._blender_dialog = dialog
    return _show_blender_dialog(dialog)


def _run_blender_dialog(ctx: Any, parent: Any = None) -> Any:
    """打开 Blender 工程导出对话框（返回对话框实例，便于测试与复用）。"""
    from .blender_project_dialog import BlenderProjectDialog

    dialog = BlenderProjectDialog(ctx, parent)
    return _show_blender_dialog(dialog)


def tool_export_widget(parent: Any, ctx: Any) -> Any:
    """模块级工厂：悬浮工具条 anchor:tool.export 导出按钮。"""
    from PyQt5.QtWidgets import QToolButton, QWidget

    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName("tool_export_button")
    button.setText("导出")
    button.setAutoRaise(True)
    button.setToolTip("导出当前页面")
    button.setPopupMode(QToolButton.InstantPopup)
    button.setMenu(_populate_export_menu(button, ctx))
    return button


def export_menu_action_factory(ctx: Any):
    """模块级工厂：右键菜单「导出当前页…」。"""
    from PyQt5.QtWidgets import QAction

    action = QAction("导出当前页…")
    action.setObjectName("export_menu_action")
    action.triggered.connect(lambda _checked=False, _ctx=ctx: _run_export_dialog(_ctx))
    return action


def _run_load_blender_recipe(ctx: Any) -> Any:
    try:
        from PyQt5.QtWidgets import QFileDialog
    except Exception:
        return None
    path, _selected = QFileDialog.getOpenFileName(
        None,
        "载入复现配置（视图 / Blender）",
        "",
        "Blender 复现配置 (*.blend.bsview.json *.bsview.json);;所有文件 (*)",
    )
    if not path:
        return None
    from .blender_project_dialog import load_recipe_by_format_dialog

    result, _dialog = load_recipe_by_format_dialog(ctx, str(path))
    if result.get("ok"):
        _toast(ctx, "info", str(result.get("message") or "复现配置已载入。"))
    else:
        _toast(ctx, "error", str(result.get("message") or "载入复现配置失败。"))
    return result


def load_blender_recipe_menu_action(ctx: Any):
    """模块级工厂：右键菜单「载入复现配置（视图 / Blender）…」。"""
    from PyQt5.QtWidgets import QAction

    action = QAction("载入复现配置（视图 / Blender）…")
    action.setObjectName("load_blender_recipe_menu_action")
    action.triggered.connect(lambda _checked=False, _ctx=ctx: _run_load_blender_recipe(_ctx))
    return action


def __getattr__(name: str) -> Any:
    """按需懒导入完整出版图/Blender 对话框与编辑器（保持插件入口零 Qt 导入）。"""
    if name == "PublicationExportDialog":
        from .publication_dialog import PublicationExportDialog as value
    elif name == "CurveStyleEditor":
        from .curve_style_editor import CurveStyleEditor as value
    elif name == "BlenderExportPanel":
        from .blender_panel import BlenderExportPanel as value
    elif name == "BlenderProjectDialog":
        from .blender_project_dialog import BlenderProjectDialog as value
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value


__all__ = [
    "BlenderExportPanel",
    "BlenderProjectDialog",
    "CurveStyleEditor",
    "PublicationExportDialog",
    "SLOT_BLENDER_TOOLBAR",
    "SLOT_EXPORT_TOOLBAR",
    "SLOT_LOAD_BLENDER_RECIPE",
    "SLOT_MENU_EXPORT",
    "SLOT_TOOL_EXPORT",
    "blender_toolbar_widget",
    "export_menu_action_factory",
    "export_toolbar_widget",
    "load_blender_recipe_menu_action",
    "tool_export_widget",
]
