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


_DATA_FORMAT_ORDER = ("mat", "npz", "txt", "csv")
_DATA_FILTER_LABELS = {
    "mat": "MATLAB Files (*.mat)",
    "npz": "NumPy Files (*.npz)",
    "txt": "Text Files (*.txt)",
    "csv": "CSV Files (*.csv)",
}


def _data_formats(formats: Any) -> List[str]:
    result: List[str] = []
    for item in formats or ():
        text = str(item or "").strip().lower()
        if text in _DATA_FORMAT_ORDER and text not in result:
            result.append(text)
    return result


def _format_from_filter(text: Any, data_formats: List[str]) -> str:
    lower = str(text or "").lower()
    if not lower:
        return ""
    for fmt in data_formats:
        if f"*.{fmt}" in lower:
            return fmt
    for fmt in _DATA_FORMAT_ORDER:
        if f"*.{fmt}" in lower:
            return fmt
    stripped = lower.strip()
    return stripped if stripped in _DATA_FORMAT_ORDER else ""


def _resolve_export_target(
    path: str, selected_filter: str, data_formats: List[str], requested: str = ""
) -> tuple:
    filter_fmt = _format_from_filter(selected_filter, data_formats)
    extension = os.path.splitext(path)[1].lstrip(".").lower()
    if filter_fmt and filter_fmt in data_formats:
        fmt = filter_fmt
    elif extension in data_formats:
        fmt = extension
    elif requested and requested in data_formats:
        fmt = requested
    else:
        fmt = data_formats[0]
    root, current = os.path.splitext(path)
    if current.lstrip(".").lower() != fmt:
        path = root + "." + fmt
    return path, fmt


def _dialog_spec(ctx: Any, page_id: str) -> Dict[str, Any]:
    service = _resolve(ctx, CORE_EXPORT)
    spec = None
    getter = getattr(service, "dialog_spec", None) if service is not None else None
    if callable(getter):
        try:
            candidate = getter(page_id)
            if isinstance(candidate, Mapping):
                spec = candidate
        except Exception:
            spec = None
    formats = _formats_for(ctx, page_id)
    if isinstance(spec, Mapping) and spec.get("ok", True):
        data_formats = _data_formats(spec.get("data_formats") or formats)
        return {
            "ok": True,
            "title": str(spec.get("title") or "导出数据"),
            "default_name": str(spec.get("default_name") or ""),
            "formats": tuple(spec.get("formats") or formats),
            "data_formats": data_formats,
        }
    data_formats = _data_formats(formats)
    title = "导出数据"
    default_name = ""
    workspace = _resolve(ctx, CORE_WORKSPACE)
    page = None
    if workspace is not None:
        try:
            page = workspace.get_page(page_id)
        except Exception:
            page = None
        if page is None:
            try:
                active = workspace.active_page()
                if str(getattr(active, "page_id", "")) == str(page_id):
                    page = active
            except Exception:
                page = None
    if page is not None:
        raw_title = str(getattr(page, "title", "") or "")
        title = f"导出{raw_title}结果" if raw_title else "导出数据"
        raw_name = raw_title or "result"
        cleaned = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in raw_name).strip("._") or "result"
        preferred = "mat" if "mat" in data_formats else (data_formats[0] if data_formats else "mat")
        default_name = f"{cleaned}.{preferred}"
    return {
        "ok": bool(data_formats) or bool(formats),
        "title": title,
        "default_name": default_name,
        "formats": tuple(formats),
        "data_formats": data_formats,
    }


def _run_export_dialog(ctx: Any, page_id: str = "", format_id: str = "") -> None:
    try:
        from PyQt5.QtWidgets import QFileDialog
    except Exception:
        return
    page_id = page_id or _active_page_id(ctx)
    if not page_id:
        _toast(ctx, "warning", "当前没有活动页面可导出。")
        return
    spec = _dialog_spec(ctx, page_id)
    data_formats = list(spec.get("data_formats") or ())
    if not data_formats:
        _toast(ctx, "warning", "当前页面不支持数据导出。")
        return
    requested = str(format_id or "").strip().lower()
    if requested not in data_formats:
        requested = ""
    ordered = list(data_formats)
    if requested:
        ordered.remove(requested)
        ordered.insert(0, requested)
    filters = ";;".join(
        _DATA_FILTER_LABELS.get(fmt, f"{fmt.upper()} Files (*.{fmt})") for fmt in ordered
    )
    path, selected = QFileDialog.getSaveFileName(
        None,
        str(spec.get("title") or "导出数据"),
        str(spec.get("default_name") or ""),
        filters,
    )
    if not path:
        return
    target, fmt = _resolve_export_target(str(path), str(selected or ""), data_formats, requested)
    if fmt not in data_formats:
        _toast(ctx, "warning", f"当前页面不支持导出格式：{fmt}")
        return
    overwrite = os.path.exists(target)
    shell = _resolve(ctx, CORE_SHELL)
    if shell is not None:
        try:
            command = shell.execute_command(
                "builtin.export:export_page",
                page_id=page_id,
                format_id=fmt,
                target_path=str(target),
                overwrite=bool(overwrite),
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
            receipt = service.export_page(page_id, fmt, str(target), overwrite=bool(overwrite))
            _toast(ctx, "info" if getattr(receipt, "ok", False) else "error", str(getattr(receipt, "message", "")))
        except Exception as exc:
            _toast(ctx, "error", f"导出失败：{exc}")


def _toast(ctx: Any, level: str, message: str) -> None:
    shell = _resolve(ctx, CORE_SHELL)
    if shell is not None:
        try:
            shell.show_toast(level, message)
        except Exception:
            pass


def _fill_export_menu(menu: Any, ctx: Any) -> None:
    menu.clear()
    page_id = _active_page_id(ctx)
    formats = _formats_for(ctx, page_id)
    data_formats = _data_formats(formats)
    if not data_formats:
        action = menu.addAction("当前页面不支持数据导出")
        action.setEnabled(False)
        return
    for fmt in data_formats:
        action = menu.addAction(f"导出为 {fmt.upper()}…")
        action.triggered.connect(
            lambda _checked=False, _ctx=ctx, _pid=page_id, _fmt=fmt: _run_export_dialog(_ctx, _pid, _fmt)
        )


def _populate_export_menu(button: Any, ctx: Any) -> Any:
    from PyQt5.QtWidgets import QMenu

    menu = QMenu(button)
    _fill_export_menu(menu, ctx)
    menu.aboutToShow.connect(lambda _m=menu, _c=ctx: _fill_export_menu(_m, _c))
    return menu


def _open_publication_dialog(
    ctx: Any, parent: Any = None, *, button: Any = None
) -> Any:
    """打开 1.x 出版图面板（冻结当前页快照）；按钮上复用单实例。"""
    from PyQt5.QtWidgets import QWidget

    from .publication_dialog import PublicationExportDialog

    dialog_parent = parent if isinstance(parent, QWidget) else None
    dialog = getattr(button, "_publication_dialog", None) if button is not None else None
    if dialog is None:
        try:
            dialog = PublicationExportDialog(dialog_parent, ctx)
        except Exception:
            return None
        if button is not None:
            button._publication_dialog = dialog
    opener = getattr(dialog, "open_for_current_view", None)
    try:
        if callable(opener):
            opener()
        else:
            dialog.show()
    except Exception:
        pass
    return dialog


def open_publication_dialog(ctx: Any, parent: Any = None) -> Any:
    """供外壳命令/快捷键调用的出版图入口。"""
    return _open_publication_dialog(ctx, parent)


def export_toolbar_widget(parent: Any, ctx: Any) -> Any:
    """模块级工厂：顶栏 anchor:tb.export 导出按钮（打开出版图面板，1.x 主色实心样式）。"""
    from PyQt5.QtCore import QSize, Qt
    from PyQt5.QtWidgets import QToolButton, QWidget
    import bandscope.ui.theme as theme

    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName("export_toolbar_button")
    button.setText("导出")
    button.setAccessibleName("导出")
    button.setToolTip("冻结当前视图，设置并导出版图")
    button.setFixedHeight(32)
    button.setMinimumWidth(74)
    button.setCursor(Qt.PointingHandCursor)
    button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
    theme.set_button_icon(button, "ic_fluent_arrow_export_regular", 15, on_accent=True)
    button.setIconSize(QSize(15, 15))

    def _apply_export_button_theme(_btn=button) -> None:
        _btn.setStyleSheet(
            f"QToolButton#export_toolbar_button {{"
            f" background-color: {theme.ACCENT}; color: {theme.ACCENT_ON};"
            f" border: none; border-radius: 6px; padding: 0 10px; font-weight: 600; }}"
            f"QToolButton#export_toolbar_button:hover {{ background-color: {theme.ACCENT_HOVER}; }}"
            f"QToolButton#export_toolbar_button::menu-indicator {{ image: none; width: 0px; }}"
        )

    button.apply_theme = _apply_export_button_theme  # type: ignore[attr-defined]
    _apply_export_button_theme()

    def _on_clicked(_checked=False, _ctx=ctx, _btn=button) -> None:
        try:
            window = _btn.window()
        except Exception:
            window = None
        _open_publication_dialog(_ctx, window, button=_btn)

    button.clicked.connect(_on_clicked)
    return button


def blender_toolbar_widget(parent: Any, ctx: Any) -> Any:
    """模块级工厂：顶栏 anchor:tb.blender Blender 入口按钮（1.x quiet 图标按钮）。"""
    from PyQt5.QtCore import QSize, Qt
    from PyQt5.QtWidgets import QToolButton, QWidget
    import bandscope.ui.theme as theme

    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName("blender_toolbar_button")
    button.setText("Blender")
    button.setToolTip("Blender 工程导出（Schema 7–13 兼容）")
    button.setFixedHeight(32)
    button.setAutoRaise(True)
    button.setCursor(Qt.PointingHandCursor)
    button.setToolButtonStyle(Qt.ToolButtonTextBesideIcon)
    theme.set_button_icon(button, "ic_fluent_cube_regular", 15)
    button.setIconSize(QSize(15, 15))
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
    """模块级工厂：悬浮工具条 anchor:tool.export 导出按钮（1.x 34×30 图标按钮）。"""
    from PyQt5.QtCore import QSize, Qt
    from PyQt5.QtWidgets import QToolButton, QWidget
    import bandscope.ui.theme as theme

    parent_widget = parent if isinstance(parent, QWidget) else None
    button = QToolButton(parent_widget)
    button.setObjectName("tool_export_button")
    button.setAccessibleName("导出结果")
    button.setAutoRaise(True)
    button.setFixedSize(28, 26)
    button.setCursor(Qt.PointingHandCursor)
    button.setToolButtonStyle(Qt.ToolButtonIconOnly)
    button.setToolTip("导出结果")
    button.setPopupMode(QToolButton.InstantPopup)
    theme.set_button_icon(button, "ic_fluent_arrow_export_regular", 16)
    button.setIconSize(QSize(16, 16))
    button.setProperty("buttonKind", "quiet")
    button.setProperty("hideMenuIndicator", True)
    button.setStyleSheet(theme.tool_button_qss("quiet"))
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
    "open_publication_dialog",
    "tool_export_widget",
]
