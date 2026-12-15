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


def _open_blender_dialog(ctx: Any, button: Any = None) -> Any:
    dialog = getattr(button, "_blender_dialog", None) if button is not None else None
    if dialog is None:
        parent = None
        if button is not None:
            try:
                parent = button.window()
            except Exception:
                parent = None
        dialog = BlenderProjectDialog(parent, ctx)
        if button is not None:
            button._blender_dialog = dialog
    try:
        dialog.show()
    except Exception:
        pass
    return dialog


def _run_blender_dialog(ctx: Any, parent: Any = None) -> Any:
    """打开 Blender 工程导出对话框（返回对话框实例，便于测试与复用）。"""
    dialog = BlenderProjectDialog(parent, ctx)
    try:
        dialog.show()
    except Exception:
        pass
    return dialog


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


class PublicationExportDialog:
    """轻量出版图导出对话框：按页面声明的出版格式导出（懒导入 Qt）。"""

    def __init__(self, parent: Any = None, ctx: Any = None, page_id: str = "") -> None:
        from PyQt5.QtWidgets import (
            QComboBox,
            QDialog,
            QDialogButtonBox,
            QDoubleSpinBox,
            QFormLayout,
            QLineEdit,
            QVBoxLayout,
        )

        self._ctx = ctx
        self._page_id = page_id or _active_page_id(ctx)
        self._dialog = QDialog(parent)
        self._dialog.setObjectName("publication_export_dialog")
        self._dialog.setWindowTitle("出版图导出")
        layout = QVBoxLayout(self._dialog)
        form = QFormLayout()
        self._format_combo = QComboBox(self._dialog)
        formats = [fmt for fmt in _formats_for(ctx, self._page_id) if fmt in ("png", "pdf", "svg")]
        self._format_combo.addItems(formats)
        form.addRow("格式", self._format_combo)
        self._dpi_spin = QDoubleSpinBox(self._dialog)
        self._dpi_spin.setRange(72.0, 2400.0)
        self._dpi_spin.setValue(300.0)
        form.addRow("DPI", self._dpi_spin)
        self._width_spin = QDoubleSpinBox(self._dialog)
        self._width_spin.setRange(20.0, 300.0)
        self._width_spin.setValue(89.0)
        form.addRow("宽度 (mm)", self._width_spin)
        self._path_edit = QLineEdit(self._dialog)
        self._path_edit.setObjectName("publication_export_path")
        form.addRow("输出路径", self._path_edit)
        layout.addLayout(form)
        from PyQt5.QtWidgets import QCheckBox
        self._recipe_check = QCheckBox("同时保存视图配方旁车 (.bsview.json)", self._dialog)
        self._recipe_check.setObjectName("publication_export_recipe_check")
        self._recipe_check.setChecked(True)
        layout.addWidget(self._recipe_check)
        buttons = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel, self._dialog)
        buttons.accepted.connect(self._on_accept)
        buttons.rejected.connect(self._dialog.reject)
        layout.addWidget(buttons)

    def exec_(self) -> int:
        return int(self._dialog.exec_())

    def _on_accept(self) -> None:
        if self._format_combo.count() == 0:
            _toast(self._ctx, "warning", "当前页面类型未声明出版图导出格式（png/pdf/svg）。")
            return
        path = str(self._path_edit.text() or "").strip()
        if not path:
            return
        fmt = str(self._format_combo.currentText() or "")
        suffix = "." + fmt
        if not os.path.splitext(path)[1]:
            path += suffix
        shell = _resolve(self._ctx, CORE_SHELL)
        export_ok = False
        if shell is not None:
            try:
                command = shell.execute_command(
                    "builtin.export:export_page",
                    page_id=self._page_id,
                    format_id=fmt,
                    target_path=path,
                    overwrite=True,
                )
                receipt = getattr(command, "result", command)
                export_ok = bool(getattr(command, "ok", True)) and bool(getattr(receipt, "ok", False))
                if not export_ok:
                    _toast(self._ctx, "error", str(getattr(receipt, "message", "") or "出版图导出失败。"))
            except Exception as exc:
                _toast(self._ctx, "error", f"出版图导出失败：{exc}")
        else:
            service = _resolve(self._ctx, CORE_EXPORT)
            if service is not None:
                try:
                    receipt = service.export_page(self._page_id, fmt, path, overwrite=True)
                    export_ok = bool(getattr(receipt, "ok", False))
                    if not export_ok:
                        _toast(self._ctx, "error", str(getattr(receipt, "message", "") or "出版图导出失败。"))
                except Exception as exc:
                    _toast(self._ctx, "error", f"出版图导出失败：{exc}")
        if export_ok and self._recipe_check.isChecked():
            from bandscope.core.view_recipe import sidecar_path
            persistence = _resolve(self._ctx, CORE_PERSISTENCE)
            if persistence is not None:
                try:
                    recipe_receipt = persistence.save_recipe(target_path=sidecar_path(path))
                    if not getattr(recipe_receipt, "ok", False):
                        _toast(
                            self._ctx,
                            "warning",
                            str(getattr(recipe_receipt, "message", "") or "保存配方旁车失败。"),
                        )
                except Exception as exc:
                    _toast(self._ctx, "warning", f"保存配方旁车失败：{exc}")
            else:
                _toast(self._ctx, "warning", "持久化服务不可用，未写入配方旁车。")
        self._dialog.accept()


class CurveStyleEditor:
    """轻量曲线样式编辑器（出版导出样式参数的界面承接）。"""

    def __init__(self, parent: Any = None, ctx: Any = None) -> None:
        from PyQt5.QtWidgets import QDoubleSpinBox, QFormLayout, QLineEdit, QWidget

        parent_widget = parent if isinstance(parent, QWidget) else None
        self.widget = QWidget(parent_widget)
        self.widget.setObjectName("curve_style_editor")
        layout = QFormLayout(self.widget)
        self.title_edit = QLineEdit(self.widget)
        self.title_edit.setObjectName("curve_style_title")
        layout.addRow("标题", self.title_edit)
        self.linewidth_spin = QDoubleSpinBox(self.widget)
        self.linewidth_spin.setRange(0.1, 10.0)
        self.linewidth_spin.setSingleStep(0.1)
        self.linewidth_spin.setValue(0.8)
        layout.addRow("线宽", self.linewidth_spin)

    def overrides(self) -> Dict[str, Any]:
        result: Dict[str, Any] = {}
        title = str(self.title_edit.text() or "").strip()
        if title:
            result["title_text"] = title
        return result


class BlenderExportPanel:
    """Blender 工程导出面板：选择 3D 页面、输出路径并启动真实工程任务。"""

    def __init__(self, parent: Any = None, ctx: Any = None) -> None:
        from PyQt5.QtCore import Qt
        from PyQt5.QtWidgets import (
            QCheckBox,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QListWidget,
            QListWidgetItem,
            QPushButton,
            QVBoxLayout,
            QWidget,
        )

        parent_widget = parent if isinstance(parent, QWidget) else None
        self._ctx = ctx
        self.last_result = None
        self.widget = QWidget(parent_widget)
        self.widget.setObjectName("blender_export_panel")
        layout = QVBoxLayout(self.widget)
        self.status_label = QLabel(self._status_text(), self.widget)
        self.status_label.setObjectName("blender_export_status")
        layout.addWidget(self.status_label)

        blender_row = QHBoxLayout()
        self.blender_path_edit = QLineEdit(self.widget)
        self.blender_path_edit.setObjectName("blender_executable_path")
        self.blender_path_edit.setPlaceholderText("Blender 可执行文件路径（留空自动探测）")
        try:
            store = ctx.settings_store() if ctx is not None else None
            if store is not None:
                self.blender_path_edit.setText(str(store.get("blender_path") or ""))
        except Exception:
            pass
        blender_row.addWidget(QLabel("Blender", self.widget))
        blender_row.addWidget(self.blender_path_edit)
        self.detect_button = QPushButton("检测", self.widget)
        self.detect_button.setObjectName("blender_detect_button")
        self.detect_button.clicked.connect(self._on_detect)
        blender_row.addWidget(self.detect_button)
        layout.addLayout(blender_row)

        self.page_list = QListWidget(self.widget)
        self.page_list.setObjectName("blender_page_list")
        try:
            from . import blender as blender_support
            candidates = blender_support.list_blender_candidate_pages(ctx)
            if not candidates:
                candidates = blender_support.list_blender_exportable_pages(ctx)
        except Exception:
            candidates = []
        for index, record in enumerate(candidates):
            item = QListWidgetItem(str(record.get("title") or record.get("page_id")))
            item.setData(Qt.UserRole, str(record.get("page_id") or ""))
            item.setFlags(item.flags() | Qt.ItemIsUserCheckable)
            item.setCheckState(Qt.Checked if index == 0 else Qt.Unchecked)
            self.page_list.addItem(item)
        layout.addWidget(QLabel("3D 页面", self.widget))
        layout.addWidget(self.page_list)

        output_row = QHBoxLayout()
        self.path_edit = QLineEdit(self.widget)
        self.path_edit.setObjectName("blender_output_path")
        self.path_edit.setPlaceholderText("输出 .blend 工程路径")
        output_row.addWidget(QLabel("输出工程", self.widget))
        output_row.addWidget(self.path_edit)
        self.browse_button = QPushButton("浏览…", self.widget)
        self.browse_button.setObjectName("blender_browse_button")
        self.browse_button.clicked.connect(self._on_browse)
        output_row.addWidget(self.browse_button)
        layout.addLayout(output_row)

        self.save_recipe_check = QCheckBox("同时保存 Blender 复现配置 (.blend.bsview.json)", self.widget)
        self.save_recipe_check.setObjectName("blender_save_recipe_check")
        self.save_recipe_check.setToolTip("需要页面具备可用的旧版科学配方；新页面默认不勾选。")
        self.save_recipe_check.setChecked(False)
        layout.addWidget(self.save_recipe_check)

        self.export_button = QPushButton("开始导出", self.widget)
        self.export_button.setObjectName("blender_export_button")
        self.export_button.clicked.connect(lambda _checked=False: self.start_export())
        layout.addWidget(self.export_button)

    def _status_text(self) -> str:
        try:
            from . import blender as blender_support
            preferred = ""
            try:
                preferred = str(self.blender_path_edit.text() or "").strip()
            except Exception:
                preferred = ""
            capabilities = blender_support.blender_capabilities(preferred_path=preferred or None)
        except Exception:
            capabilities = {}
        if capabilities.get("available"):
            return f"Blender：{capabilities.get('executable')}"
        error = str(capabilities.get("error") or "")
        return "未检测到 Blender：请先安装或在设置中指定可执行文件路径。" + (f"（{error}）" if error else "")

    def _on_detect(self) -> None:
        preferred = str(self.blender_path_edit.text() or "").strip() or None
        try:
            from . import blender as blender_support
            executable = blender_support.resolve_blender_executable(self._ctx, preferred)
            if executable is None:
                _toast(self._ctx, "warning", "未检测到有效的 Blender 可执行文件。")
                return
            self.blender_path_edit.setText(str(executable))
            blender_support.remember_blender_executable(self._ctx, executable)
            self.status_label.setText(self._status_text())
            _toast(self._ctx, "info", f"已检测到 Blender：{executable}")
        except Exception as exc:
            _toast(self._ctx, "error", f"Blender 检测失败：{exc}")
            return

    def _on_browse(self) -> None:
        try:
            from PyQt5.QtWidgets import QFileDialog
        except Exception:
            return
        path, _selected = QFileDialog.getSaveFileName(
            self.widget,
            "导出 Blender 工程",
            str(self.path_edit.text() or ""),
            "Blender 工程 (*.blend)",
        )
        if path:
            if not str(path).lower().endswith(".blend"):
                path = str(path) + ".blend"
            self.path_edit.setText(str(path))

    def selected_page_ids(self) -> List[str]:
        from PyQt5.QtCore import Qt
        selected = []
        for index in range(self.page_list.count()):
            item = self.page_list.item(index)
            if item.checkState() == Qt.Checked:
                page_id = str(item.data(Qt.UserRole) or "")
                if page_id:
                    selected.append(page_id)
        return selected

    def start_export(self, overwrite: bool = False) -> bool:
        page_ids = self.selected_page_ids()
        if not page_ids:
            self.status_label.setText("请至少勾选一个 3D 页面。")
            _toast(self._ctx, "warning", "请至少勾选一个 3D 页面。")
            return False
        path = str(self.path_edit.text() or "").strip()
        if not path:
            self.status_label.setText("请选择输出 .blend 工程路径。")
            _toast(self._ctx, "warning", "请选择输出 .blend 工程路径。")
            return False
        if not path.lower().endswith(".blend"):
            path = path + ".blend"
            self.path_edit.setText(path)
        try:
            from . import blender as blender_support
            self.status_label.setText("正在导出 Blender 工程…")
            result = blender_support.export_blender_project(
                self._ctx,
                target_path=path,
                page_ids=page_ids,
                overwrite=bool(overwrite),
                save_recipe=bool(self.save_recipe_check.isChecked()),
                blender_path=str(self.blender_path_edit.text() or "").strip() or None,
            )
        except Exception as exc:
            self.status_label.setText(f"Blender 导出失败：{exc}")
            _toast(self._ctx, "error", f"Blender 导出失败：{exc}")
            return False
        self.last_result = result
        self.status_label.setText(f"Blender 工程已导出：{result.blend_path}")
        _toast(self._ctx, "info", f"Blender 工程已导出：{result.blend_path}")
        return True


class BlenderProjectDialog:
    """Blender 工程导出对话框：嵌入真实导出面板并可直接启动任务。"""

    def __init__(self, parent: Any = None, ctx: Any = None) -> None:
        from PyQt5.QtWidgets import QDialog, QDialogButtonBox, QVBoxLayout

        self._ctx = ctx
        self._dialog = QDialog(parent)
        self._dialog.setObjectName("blender_project_dialog")
        self._dialog.setWindowTitle("Blender 工程导出")
        layout = QVBoxLayout(self._dialog)
        self.panel = BlenderExportPanel(self._dialog, ctx)
        layout.addWidget(self.panel.widget)
        buttons = QDialogButtonBox(QDialogButtonBox.Close, self._dialog)
        buttons.rejected.connect(self._dialog.reject)
        layout.addWidget(buttons)

    def show(self) -> None:
        self._dialog.show()

    def exec_(self) -> int:
        return int(self._dialog.exec_())


__all__ = [
    "BlenderExportPanel",
    "BlenderProjectDialog",
    "CurveStyleEditor",
    "PublicationExportDialog",
    "SLOT_BLENDER_TOOLBAR",
    "SLOT_EXPORT_TOOLBAR",
    "SLOT_MENU_EXPORT",
    "SLOT_TOOL_EXPORT",
    "blender_toolbar_widget",
    "export_menu_action_factory",
    "export_toolbar_widget",
    "tool_export_widget",
]
