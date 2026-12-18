# -*- coding: utf-8 -*-
"""Phase 3 导出入口回归：顶栏「导出」打开出版图对话框，悬浮导出仍按页导出数据。"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtWidgets import QWidget

from bandscope.builtin.export.entry import (
    COMMAND_OPEN_PUBLICATION_DIALOG,
    ExportPlugin,
)
from bandscope.builtin.export.ui import export_toolbar_widget, tool_export_widget
from bandscope.contracts.persistence import ExportReceipt
from bandscope.contracts.services import CORE_EXPORT, CORE_SHELL, CORE_WORKSPACE
from tests.builtin.test_display_controls_support import (
    ensure_app,
    make_harness_kernel,
    process_events,
)


class _FakeCtx:
    def __init__(self, services):
        self.services = dict(services)
        self.plugin_id = "builtin.export"

    def get_service(self, service_id, required=False):
        return self.services.get(service_id)


class _FakeWorkspace:
    def __init__(self, page_id="page-1"):
        self.page = SimpleNamespace(page_id=page_id, page_kind="probe:page")
        self.active_page_id = page_id

    def active_page(self):
        return self.page

    def get_page(self, page_id):
        return self.page if str(page_id) == self.page.page_id else None


class _FakeExportService:
    def __init__(self):
        self.calls = []

    def list_formats(self, page_id):
        return ("npz", "txt")

    def export_page(self, page_id, format_id, target_path, *, overwrite=False):
        self.calls.append((str(page_id), str(format_id), str(target_path), bool(overwrite)))
        return ExportReceipt(
            ok=True,
            code="ok",
            message="导出完成",
            path=str(target_path),
            format_id=str(format_id),
            bytes_written=12,
        )


class _FakePublicationDialog:
    instances = []

    def __init__(self, parent=None, ctx=None, **kwargs):
        self.parent = parent
        self.ctx = ctx
        self.opened = 0
        self.show_count = 0
        _FakePublicationDialog.instances.append(self)

    def open_for_current_view(self):
        self.opened += 1
        return True

    def show(self):
        self.show_count += 1

    def deleteLater(self):
        return None


class _FakeShell:
    def __init__(self):
        self.commands = {}

    def register_command(self, command_id, title, handler, *, shortcut="", when=None):
        self.commands[str(command_id)] = {
            "title": str(title),
            "handler": handler,
            "shortcut": str(shortcut),
            "when": when,
        }

        class _Disposable:
            def release(self_inner):
                return None

        return _Disposable()


class ExportEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        _FakePublicationDialog.instances = []
        self.workspace = _FakeWorkspace()
        self.export = _FakeExportService()
        self.ctx = _FakeCtx(
            {
                CORE_WORKSPACE: self.workspace,
                CORE_EXPORT: self.export,
            }
        )
        self.parent = QWidget()

    def tearDown(self):
        try:
            self.parent.close()
            self.parent.deleteLater()
            process_events(self.app)
        finally:
            process_events(self.app)

    def test_top_bar_export_has_no_menu_and_opens_publication_dialog(self):
        import bandscope.builtin.export.publication_dialog as pubmod

        with patch.object(pubmod, "PublicationExportDialog", _FakePublicationDialog):
            button = export_toolbar_widget(self.parent, self.ctx)
            self.assertEqual(button.objectName(), "export_toolbar_button")
            self.assertEqual(button.text(), "导出")
            self.assertEqual(button.accessibleName(), "导出")
            self.assertEqual(button.toolTip(), "冻结当前视图，设置并导出版图")
            self.assertIsNone(button.menu())
            self.assertEqual(_FakePublicationDialog.instances, [])

            button.click()
            self.assertEqual(len(_FakePublicationDialog.instances), 1)
            dialog = _FakePublicationDialog.instances[0]
            self.assertIs(dialog.ctx, self.ctx)
            self.assertEqual(dialog.opened, 1)

            button.click()
            self.assertEqual(len(_FakePublicationDialog.instances), 1)
            self.assertEqual(dialog.opened, 2)

    def test_floating_export_has_no_menu_indicator_after_theme_refresh(self):
        from bandscope.ui import theme

        button = tool_export_widget(self.parent, self.ctx)
        menu = button.menu()
        self.assertIsNotNone(menu)
        self.assertTrue(button.property("hideMenuIndicator"))
        theme.apply_widget_theme(self.parent)
        with_menu = button.grab().toImage()
        button.setMenu(None)
        self.assertEqual(with_menu, button.grab().toImage())

    def test_floating_export_remains_per_page_data_export(self):
        button = tool_export_widget(self.parent, self.ctx)
        self.assertEqual(button.objectName(), "tool_export_button")
        self.assertEqual((button.width(), button.height()), (28, 26))
        self.assertEqual(button.accessibleName(), "导出结果")
        self.assertEqual(button.toolTip(), "导出结果")
        menu = button.menu()
        self.assertIsNotNone(menu)
        labels = [action.text() for action in menu.actions()]
        self.assertEqual(labels, ["导出为 NPZ…", "导出为 TXT…"])

        target = "D:/tmp/out/result.npz"
        with patch(
            "PyQt5.QtWidgets.QFileDialog.getSaveFileName",
            return_value=(target, "导出文件 (*.npz)"),
        ):
            npz_action = next(a for a in menu.actions() if "NPZ" in a.text())
            npz_action.trigger()
        self.assertEqual(self.export.calls, [("page-1", "npz", target, False)])

    def test_ctrl_s_publication_command_is_registered(self):
        kernel = make_harness_kernel()
        self.addCleanup(kernel.shutdown)
        shell = _FakeShell()

        class _ShellBackend:
            def activate(self, ctx):
                ctx.register_service(CORE_SHELL, shell, version="2.0")

            def deactivate(self):
                return None

        kernel.activate(_ShellBackend(), plugin_id="test.shell", version="2.0.0")
        instance = kernel.activate(
            ExportPlugin(), plugin_id="builtin.export", version="2.0.0"
        )
        self.addCleanup(instance.deactivate)
        self.assertIn(COMMAND_OPEN_PUBLICATION_DIALOG, shell.commands)
        self.assertEqual(COMMAND_OPEN_PUBLICATION_DIALOG, "builtin.export:open_publication_dialog")
        entry = shell.commands[COMMAND_OPEN_PUBLICATION_DIALOG]
        self.assertEqual(entry["shortcut"], "")
        self.assertTrue(callable(entry["handler"]))

        import bandscope.builtin.export.publication_dialog as pubmod

        with patch.object(pubmod, "PublicationExportDialog", _FakePublicationDialog):
            result = entry["handler"]()
        self.assertIsInstance(result, _FakePublicationDialog)
        self.assertEqual(_FakePublicationDialog.instances[0].opened, 1)


if __name__ == "__main__":
    unittest.main()
