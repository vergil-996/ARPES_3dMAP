# -*- coding: utf-8 -*-
"""builtin.shell 设置窗口（扩展点驱动）、插件管理页与核心服务提供者页测试。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QLabel, QPushButton, QWidget

from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_SHELL, EXT_SETTINGS_PAGES
from bandscope.contracts.ui import CommandReceipt, SettingsPageSpec
from tests.support.plugin2_harness import HarnessKernel, HarnessSettingsStore

from tests.builtin.test_shell_slots import _shell_plugin, make_harness_kernel


class _AppMixin:
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def tearDown(self):
        import bandscope.ui.theme as theme

        theme.set_theme("light")
        app = QApplication.instance()
        if app is not None:
            from PyQt5.QtCore import QCoreApplication, QEvent

            QCoreApplication.sendPostedEvents(None, QEvent.DeferredDelete)
            app.processEvents()


class _PageProbePlugin(BandScopePlugin):
    """贡献设置页，并记录自身启动计数与页面关闭钩子。"""

    def __init__(self, page_specs, factory):
        self.page_specs = page_specs
        self.factory = factory
        self.ctx = None

    def activate(self, ctx):
        self.ctx = ctx
        for spec in self.page_specs:
            ctx.contribute(EXT_SETTINGS_PAGES, spec)

    def deactivate(self):
        pass


class SettingsDialogTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def test_extension_point_pages_and_selection(self):
        imports = []

        def general_factory(parent, ctx):
            imports.append(("general", ctx.plugin_id if ctx else ""))
            label = QLabel("通用设置页", parent)
            label.setObjectName("ProbeGeneralPage")
            return label

        made = {"probe.plugin:settings": 0}

        def plugin_factory(parent, ctx):
            made["probe.plugin:settings"] += 1
            label = QLabel("探针插件设置页", parent)
            label.setObjectName("ProbePluginSettingsPage")
            return label

        specs = [
            SettingsPageSpec(
                page_id="probe.general:main",
                title="外观与行为",
                category="anchor:settings.general",
                factory=general_factory,
                order=5.0,
            ),
            SettingsPageSpec(
                page_id="probe.plugin:settings",
                title="探针设置",
                category="anchor:settings.plugins",
                factory=plugin_factory,
                order=20.0,
            ),
        ]
        probe_instance = self.kernel.activate(
            _PageProbePlugin(specs, None), plugin_id="probe.pages", version="1.0.0"
        )
        dialog = self.shell._open_settings_dialog()
        self.app.processEvents()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(
            dialog.available_page_ids(),
            (
                "builtin.shell:language",
                "probe.general:main",
                "builtin.shell:plugins",
                "builtin.shell:storage",
                "probe.plugin:settings",
                "builtin.shell:providers",
            ),
        )
        # 默认选中第一个分类的第一页
        self.assertEqual(dialog.current_page_id, "builtin.shell:language")
        self.assertTrue(dialog.select_page("probe.general:main"))
        self.assertEqual(dialog.current_page_id, "probe.general:main")
        page = dialog.page_widget("probe.general:main")
        self.assertEqual(page.objectName(), "ProbeGeneralPage")
        self.assertEqual(imports[0][0], "general")
        self.assertEqual(made["probe.plugin:settings"], 1)

        # 按分类短名 / 锚点 / 精确 page_id 选择
        self.assertTrue(dialog.select_page("plugins"))
        self.assertEqual(dialog.current_page_id, "builtin.shell:plugins")
        self.assertTrue(dialog.select_page("probe.plugin:settings"))
        self.assertEqual(dialog.current_page_id, "probe.plugin:settings")
        self.assertEqual(
            dialog.page_widget("probe.plugin:settings").objectName(),
            "ProbePluginSettingsPage",
        )
        self.assertTrue(dialog.select_page("anchor:settings.providers"))
        self.assertEqual(dialog.current_page_id, "builtin.shell:providers")
        self.assertTrue(dialog.select_page("anchor:settings.general"))
        self.assertEqual(dialog.current_page_id, "builtin.shell:language")
        self.assertFalse(dialog.select_page("anchor:settings.updates"))
        self.assertEqual(dialog.current_page_id, "builtin.shell:language")
        self.assertFalse(dialog.select_page("definitely-missing"))

        # 贡献被释放后刷新自动重建导航并移除页面
        probe_instance.deactivate()
        rebuilt = dialog.refresh_pages()
        self.assertTrue(rebuilt)
        self.assertNotIn("probe.general:main", dialog.available_page_ids())
        self.assertNotIn("probe.plugin:settings", dialog.available_page_ids())
        self.assertEqual(
            dialog.available_page_ids(),
            ("builtin.shell:language", "builtin.shell:plugins", "builtin.shell:storage", "builtin.shell:providers"),
        )
        dialog.close()
        self.app.processEvents()

    def test_page_shutdown_hook_runs_on_hide_and_close(self):
        shutdown_calls = []

        class _ClosablePage(QWidget):
            def shutdown(self):
                shutdown_calls.append("shutdown")

        def factory(parent, ctx):
            return _ClosablePage(parent)

        self.kernel.activate(
            _PageProbePlugin(
                [
                    SettingsPageSpec(
                        page_id="probe.closable:page",
                        title="可关闭页",
                        category="anchor:settings.general",
                        factory=factory,
                    )
                ],
                None,
            ),
            plugin_id="probe.closable",
            version="1.0.0",
        )
        dialog = self.shell._open_settings_dialog("probe.closable:page")
        self.app.processEvents()
        self.assertEqual(dialog.current_page_id, "probe.closable:page")
        self.assertEqual(shutdown_calls, [])
        dialog.close()
        self.app.processEvents()
        self.assertEqual(shutdown_calls, ["shutdown"])
        dialog.show()
        self.app.processEvents()
        dialog.close()
        self.app.processEvents()
        self.assertEqual(shutdown_calls, ["shutdown", "shutdown"])

    def test_open_settings_without_page_keeps_default(self):
        dialog = self.shell._open_settings_dialog("updates")
        self.app.processEvents()
        self.assertEqual(dialog.current_page_id, "builtin.shell:language")
        dialog.close()
        self.app.processEvents()


# --------------------------------------------------------------------------- 插件管理页


class _FakeAdminBackend:
    """插件管理后端替身：记录全部动作并在内存中维护已安装列表。"""

    def __init__(self, directory: str):
        self.directory = directory
        self.calls = []
        self.records = {
            "probe.plugin": {
                "plugin_id": "probe.plugin",
                "name": "探针插件",
                "version": "1.2.0",
                "enabled": True,
                "description": "测试用外部插件",
            },
            "other.plugin": {
                "plugin_id": "other.plugin",
                "name": "其他插件",
                "version": "0.9.0",
                "enabled": False,
                "description": "另一个测试插件",
            },
        }
        self.projects = [
            {
                "plugin_id": "probe.project",
                "name": "制作项目",
                "path": str(Path(directory) / "probe.project"),
                "status": "可编辑",
            }
        ]
        self.catalog_calls = []

    def list_installed(self):
        from bandscope.builtin.shell.plugin_manager import InstalledPluginInfo

        return tuple(
            InstalledPluginInfo(
                plugin_id=item["plugin_id"],
                name=item["name"],
                version=item["version"],
                enabled=bool(item["enabled"]),
                description=item.get("description", ""),
                status_text="" if item["enabled"] else "已停用",
            )
            for item in self.records.values()
        )

    def list_projects(self):
        from bandscope.builtin.shell.plugin_manager import AuthoringProjectInfo

        return tuple(AuthoringProjectInfo(**item) for item in self.projects)

    def projects_directory(self):
        return self.directory

    def catalog_snapshot(self, *, refresh=False):
        from bandscope.builtin.shell.plugin_manager import CatalogEntryView, CatalogSnapshot

        self.catalog_calls.append(bool(refresh))
        return CatalogSnapshot(
            ok=True,
            origin="network" if refresh else "cache",
            source="github",
            source_label="GitHub（默认）",
            verified_at="2026-12-16T00:00:00+00:00",
            host_version="2.0.0",
            revision=3,
            message="",
            entries=(
                CatalogEntryView(
                    plugin_id="probe.plugin",
                    name="探针插件",
                    version="1.3.0",
                    status="update_available",
                    status_text="可更新：1.2.0 → 1.3.0",
                    can_install=True,
                    signed=True,
                    requires_app=">=2.0.0,<3.0.0",
                    api_version="2.0",
                ),
                CatalogEntryView(
                    plugin_id="new.plugin",
                    name="新插件",
                    version="1.0.0",
                    status="installable",
                    status_text="可安装：1.0.0",
                    can_install=True,
                    signed=True,
                    requires_app=">=2.0.0,<3.0.0",
                    api_version="2.0",
                ),
            ),
        )

    def install_package(self, path):
        self.calls.append(("install_package", str(path)))
        return CommandReceipt(True, "ok", f"已安装插件包：{Path(path).name}")

    def set_enabled(self, plugin_id, enabled):
        self.calls.append(("set_enabled", plugin_id, bool(enabled)))
        if plugin_id in self.records:
            self.records[plugin_id]["enabled"] = bool(enabled)
        return CommandReceipt(True, "ok", f"{plugin_id} 已{'启用' if enabled else '停用'}")

    def uninstall(self, plugin_id):
        self.calls.append(("uninstall", plugin_id))
        self.records.pop(plugin_id, None)
        return CommandReceipt(True, "ok", f"已卸载 {plugin_id}")

    def import_project_folder(self, directory):
        self.calls.append(("import_project_folder", str(directory)))
        self.projects.append(
            {
                "plugin_id": "imported.project",
                "name": "导入的项目",
                "path": str(directory),
                "status": "已导入",
            }
        )
        return CommandReceipt(True, "ok", f"已导入工程：{Path(directory).name}")

    def open_projects_directory(self):
        self.calls.append(("open_projects_directory",))
        return CommandReceipt(True, "ok", f"制作工程目录：{self.directory}", result=self.directory)

    def install_catalog_entry(self, entry):
        self.calls.append(("install_catalog_entry", entry.plugin_id, entry.version))
        self.records[entry.plugin_id] = {
            "plugin_id": entry.plugin_id,
            "name": entry.name,
            "version": entry.version,
            "enabled": True,
            "description": "",
        }
        return CommandReceipt(True, "ok", f"已从官方目录安装 {entry.plugin_id} {entry.version}")


class PluginManagerPageTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)
        self.backend = _FakeAdminBackend(self.tmp.name)
        from bandscope.kernel.caller import caller_scope

        with caller_scope("builtin.shell", context=self.shell_instance.context):
            self.shell.bind_plugin_admin(self.backend)
        self.probe_instance = self.kernel.activate(
            _PageProbePlugin(
                [
                    SettingsPageSpec(
                        page_id="probe.plugin:settings",
                        title="探针设置",
                        category="anchor:settings.plugins",
                        factory=lambda parent, ctx: QLabel("探针设置页", parent),
                        order=20.0,
                    )
                ],
                None,
            ),
            plugin_id="probe.pages",
            version="1.0.0",
        )

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def _open_manager(self):
        dialog = self.shell._open_settings_dialog("builtin.shell:plugins")
        self.app.processEvents()
        page = dialog.page_widget("builtin.shell:plugins")
        return dialog, page

    def test_tabs_rows_and_per_item_settings_entry(self):
        from bandscope.builtin.shell.plugin_manager import PluginManagerPage

        dialog, page = self._open_manager()
        self.assertIsInstance(page, PluginManagerPage)
        self.assertEqual(page.tabs.count(), 3)
        self.assertEqual(page.tabs.tabText(0), "已安装")
        self.assertEqual(page.tabs.tabText(1), "官方目录")
        self.assertEqual(page.tabs.tabText(2), "制作工程")
        self.assertEqual(page.table.rowCount(), 2)
        names = [page.table.item(row, 0).text() for row in range(2)]
        self.assertEqual(names, ["探针插件", "其他插件"])
        self.assertTrue(page._settings_buttons["probe.plugin"].isEnabled())
        self.assertFalse(page._settings_buttons["other.plugin"].isEnabled())

        # 条目级设置入口：点击后设置窗口跳到该插件的设置页
        page._settings_buttons["probe.plugin"].click()
        self.app.processEvents()
        self.assertEqual(dialog.current_page_id, "probe.plugin:settings")
        self.assertIsNotNone(dialog.page_widget("probe.plugin:settings"))

        # 冒烟确认没有后台线程残留
        page.shutdown()
        dialog.close()
        self.app.processEvents()

    def test_toggle_uninstall_install_and_project_actions(self):
        dialog, page = self._open_manager()
        page._confirm_handler = lambda title, text: True

        # 停用探针插件 → 后端收到 set_enabled(False)，行状态刷新为已停用
        def _row_button(row, object_name):
            cell = page.table.cellWidget(row, 4)
            self.assertIsNotNone(cell)
            from PyQt5.QtWidgets import QPushButton as _QPushButton

            button = cell.findChild(_QPushButton, object_name)
            self.assertIsNotNone(button, object_name)
            return button

        toggle = _row_button(0, "pluginToggleButton::probe.plugin")
        self.assertEqual(toggle.text(), "停用")
        toggle.click()
        self.app.processEvents()
        self.assertIn(("set_enabled", "probe.plugin", False), self.backend.calls)
        self.assertEqual(page.table.item(0, 2).text(), "已停用")
        refreshed_toggle = _row_button(0, "pluginToggleButton::probe.plugin")
        self.assertEqual(refreshed_toggle.text(), "启用")

        # 卸载：确认框拒绝时不调用后端
        from PyQt5.QtWidgets import QPushButton as _QPushButton

        page._confirm_handler = lambda title, text: False
        uninstall = _row_button(1, "pluginUninstallButton::other.plugin")
        uninstall.click()
        self.app.processEvents()
        self.assertNotIn(("uninstall", "other.plugin"), self.backend.calls)
        self.assertEqual(page.table.rowCount(), 2)

        page._confirm_handler = lambda title, text: True
        uninstall = _row_button(1, "pluginUninstallButton::other.plugin")
        uninstall.click()
        self.app.processEvents()
        self.assertIn(("uninstall", "other.plugin"), self.backend.calls)
        self.assertEqual(page.table.rowCount(), 1)

        # 安装本地插件包
        receipt = page._install_package("C:/tmp/demo.bsplugin")
        self.assertTrue(receipt.ok)
        self.assertIn(("install_package", "C:/tmp/demo.bsplugin"), self.backend.calls)
        self.assertIn("demo.bsplugin", page.message_label.text())

        # 制作工程：目录 / 导入 / 列表
        from unittest import mock

        with mock.patch(
            "bandscope.builtin.shell.plugin_manager.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            receipt = page._open_projects_directory()
        self.assertTrue(receipt.ok)
        self.assertIn(("open_projects_directory",), self.backend.calls)
        self.assertEqual(open_url.call_count, 1)
        page._import_folder(str(Path(self.tmp.name) / "imported"))
        self.assertIn(
            ("import_project_folder", str(Path(self.tmp.name) / "imported")),
            self.backend.calls,
        )
        self.assertEqual(page.projects_table.rowCount(), 2)
        self.assertIn(self.tmp.name, page.projects_dir_label.text())
        self.assertIn(self.backend.directory, page.location_label.text())
        dialog.close()
        self.app.processEvents()

    def test_transfer_confirms_copy_and_installed_scope_reads_back_after_failure(self):
        from unittest.mock import Mock, patch
        from PyQt5.QtWidgets import QComboBox, QDialog
        from bandscope.contracts.ui import CommandReceipt

        self.backend.projects[0].update(version="1.0", digest="source-digest")
        self.backend.handoff_project = Mock(return_value=CommandReceipt(True, "ok", "已复制"))
        ranges = {"calc": dict(title="分析", scope="manual", declared="internal", legacy=True)}
        self.backend.action_ranges = lambda pid: ranges if pid == "probe.plugin" else {}
        self.backend.set_action_range = Mock(side_effect=OSError("无法写入"))
        dialog, page = self._open_manager()
        page.projects_table.selectRow(0)
        page._confirm_handler = lambda *_: False
        page.btn_handoff.click()
        self.backend.handoff_project.assert_not_called()
        page._confirm_handler = lambda *_: True
        page.btn_handoff.click()
        self.assertEqual(self.backend.handoff_project.call_args.args[0].digest, "source-digest")
        button = page.findChild(QPushButton, "pluginActionAccess::probe.plugin")
        self.assertIsNotNone(button)
        with patch.object(QDialog, "exec_", return_value=0):
            button.click()
        editor = next(w for w in page.findChildren(QDialog) if w.windowTitle() == "助手权限")
        self.assertTrue(any("沿用旧版设置" in w.text() for w in editor.findChildren(QLabel)))
        combo = editor.findChild(QComboBox)
        self.assertEqual(combo.count(), 2)
        self.assertEqual(combo.currentData(), "manual")
        combo.setCurrentIndex(1)
        combo.activated.emit(1)
        self.backend.set_action_range.assert_called_once_with("probe.plugin", "calc", "internal")
        self.assertEqual(combo.currentData(), "manual")
        self.assertIn("未更新", page.hint.text())
        dialog.close()

    def test_catalog_tab_refresh_select_and_install(self):
        dialog, page = self._open_manager()
        page._confirm_handler = lambda title, text: True
        # 初次构造只读缓存，不联网
        self.assertEqual(self.backend.catalog_calls, [False])
        self.assertEqual(page.catalog_table.rowCount(), 2)
        self.assertIn("离线", page.catalog_status.text())
        self.assertIn("缓存", page.catalog_status.text())
        self.assertIn("GitHub", page.catalog_status.text())
        self.assertIn("2.0.0", page.catalog_status.text())

        # 刷新目录联网一次
        page.btn_catalog_refresh.click()
        self.app.processEvents()
        self.assertEqual(self.backend.catalog_calls, [False, True])
        self.assertIn("目录已更新", page.catalog_status.text())

        # 选中探针插件行：可更新，按钮文案“更新…”
        target_row = None
        for row in range(page.catalog_table.rowCount()):
            if page.catalog_table.item(row, 0).data(Qt.UserRole) == "probe.plugin":
                target_row = row
                break
        self.assertIsNotNone(target_row)
        page.catalog_table.selectRow(target_row)
        self.app.processEvents()
        self.assertTrue(page.btn_catalog_install.isEnabled())
        self.assertEqual(page.btn_catalog_install.text(), "更新…")
        self.assertIn("已签名", page.catalog_table.item(target_row, 3).text())
        self.assertIn("可更新", page.catalog_table.item(target_row, 2).text())

        page.btn_catalog_install.click()
        self.app.processEvents()
        self.assertIn(
            ("install_catalog_entry", "probe.plugin", "1.3.0"), self.backend.calls
        )
        self.assertIn("probe.plugin", page.message_label.text())
        dialog.close()
        self.app.processEvents()

    def test_default_backend_without_updates_or_installer_degrades_honestly(self):
        # 未绑定内核插件管理服务、未加载 core.updates 时，默认后端如实返回不可用回执
        kernel = make_harness_kernel()
        shell_instance = kernel.activate(_shell_plugin(), plugin_id="builtin.shell", version="2.0.0")
        try:
            shell = kernel.service(CORE_SHELL)
            from bandscope.kernel.caller import caller_scope

            with caller_scope("builtin.shell", context=shell_instance.context):
                backend = shell.plugin_admin()
            self.assertEqual(list(backend.list_installed()), [])
            snapshot = backend.catalog_snapshot(refresh=False)
            self.assertFalse(snapshot.ok)
            self.assertIn("core.updates", snapshot.message)
            receipt = backend.install_package("C:/tmp/x.bsplugin")
            self.assertFalse(receipt.ok)
            self.assertEqual(receipt.code, "plugin_not_loaded")
            receipt = backend.set_enabled("x.plugin", True)
            self.assertFalse(receipt.ok)
            receipt = backend.uninstall("x.plugin")
            self.assertFalse(receipt.ok)
            receipt = backend.import_project_folder("C:/tmp/proj")
            self.assertFalse(receipt.ok)
            directory_receipt = backend.open_projects_directory()
            self.assertTrue(directory_receipt.ok)
            self.assertIn("projects", str(directory_receipt.result))
        finally:
            kernel.shutdown()


# --------------------------------------------------------------------------- 核心服务提供者页


class ProviderSettingsTests(_AppMixin, unittest.TestCase):
    def setUp(self):
        self.kernel = make_harness_kernel()
        self.shell_instance = self.kernel.activate(
            _shell_plugin(), plugin_id="builtin.shell", version="2.0.0"
        )
        self.shell = self.kernel.service(CORE_SHELL)
        self.store = HarnessSettingsStore()
        self.declarations = [
            {
                "plugin_id": "demo.fake_data",
                "name": "假数据服务",
                "version": "1.0.0",
                "service_ids": ("core.data", "core.compute"),
                "origin": "local_unsigned",
            },
            {
                "plugin_id": "demo.fake_shell",
                "name": "假外壳",
                "version": "0.5.0",
                "service_ids": ("core.shell",),
                "origin": "local_unsigned",
            },
        ]

    def tearDown(self):
        try:
            self.kernel.shutdown()
        finally:
            super().tearDown()

    def _adapter(self, **kwargs):
        from bandscope.builtin.shell.provider_settings import LocalProviderPolicyAdapter

        return LocalProviderPolicyAdapter(
            self.store,
            installed_providers=kwargs.pop("installed_providers", self.declarations),
            **kwargs,
        )

    def _open_providers(self, adapter):
        from bandscope.builtin.shell.settings_dialog import SettingsDialog
        from bandscope.builtin.shell.provider_settings import CoreProvidersPage

        from bandscope.kernel.caller import caller_scope

        with caller_scope("builtin.shell", context=self.shell_instance.context):
            self.shell.bind_provider_admin(adapter)
        dialog = SettingsDialog(self.shell)
        dialog.show()
        self.app.processEvents()
        self.assertTrue(dialog.select_page("providers"))
        page = dialog.page_widget("builtin.shell:providers")
        self.assertIsInstance(page, CoreProvidersPage)
        return dialog, page

    def test_snapshot_shows_active_default_and_candidates(self):
        adapter = self._adapter()
        dialog, page = self._open_providers(adapter)
        self.assertEqual(len(page.rows), 9)
        self.assertIn("core.data", page.rows)
        self.assertIn("core.shell", page.rows)
        combo = page.combos["core.data"]
        candidate_ids = [combo.itemData(index) for index in range(combo.count())]
        self.assertIn("builtin.data", candidate_ids)
        self.assertIn("demo.fake_data", candidate_ids)
        self.assertEqual(combo.currentData(), "builtin.data")
        self.assertIn("builtin.data", page.active_labels["core.data"].text())
        self.assertIn("随附默认", page.active_labels["core.data"].text())
        # 当前即默认，恢复默认按钮禁用；切换按钮也因目标=当前而禁用
        self.assertFalse(page.switch_buttons["core.data"].isEnabled())
        self.assertFalse(page.restore_buttons["core.data"].isEnabled())
        self.assertTrue(page.quarantine_labels["core.data"].isHidden())
        dialog.close()
        self.app.processEvents()

    def test_explicit_confirmed_switch_persists_and_can_restore_default(self):
        adapter = self._adapter()
        dialog, page = self._open_providers(adapter)
        combo = page.combos["core.data"]
        combo.setCurrentIndex(combo.findData("demo.fake_data"))
        self.app.processEvents()
        self.assertTrue(page.switch_buttons["core.data"].isEnabled())

        # 确认框拒绝：不写入任何持久化状态
        self.shell._provider_confirm_handler = lambda service_id, current, target: False
        page.switch_buttons["core.data"].click()
        self.app.processEvents()
        self.assertEqual(self.store.get("core_providers"), None)
        self.assertEqual(page.active_labels["core.data"].text().split("：")[1].split("　")[0], "builtin.data")
        self.assertIn("已取消切换", page.status_labels["core.data"].text())

        # 确认框同意：切换并持久化在设置存储
        self.shell._provider_confirm_handler = lambda service_id, current, target: True
        page.switch_buttons["core.data"].click()
        self.app.processEvents()
        self.assertEqual(self.store.get("core_providers"), {"core.data": "demo.fake_data"})
        self.assertIn("demo.fake_data", page.active_labels["core.data"].text())
        self.assertIn("重启应用", page.status_labels["core.data"].text())
        self.assertTrue(page.restore_buttons["core.data"].isEnabled())
        # 通知事件已发布（供内核/宿主订阅）
        self.assertTrue(
            any(topic == "shell.core_provider_changed" for topic, _ in self.kernel.events())
        )

        # 持久化验证：同一存储上的新适配器与全新设置窗口都读到切换后的提供者
        reopened = self._adapter()
        active = {s.service_id: s.active_provider for s in reopened.snapshot()}
        self.assertEqual(active["core.data"], "demo.fake_data")
        self.assertEqual(active["core.shell"], "builtin.shell")
        dialog2, page2 = self._open_providers(reopened)
        self.assertIn("demo.fake_data", page2.active_labels["core.data"].text())
        self.assertTrue(page2.restore_buttons["core.data"].isEnabled())

        # 一键恢复默认：确认后清除覆盖表并恢复随附默认提供者
        self.shell._provider_confirm_handler = lambda service_id, current, target: True
        page2.restore_buttons["core.data"].click()
        self.app.processEvents()
        self.assertEqual(self.store.get("core_providers"), {})
        self.assertIn("builtin.data", page2.active_labels["core.data"].text())
        self.assertFalse(page2.restore_buttons["core.data"].isEnabled())
        dialog2.close()
        dialog.close()
        self.app.processEvents()

    def test_core_provider_switch_is_not_silent_and_validates_targets(self):
        adapter = self._adapter()
        # 未安装/未声明提供者
        bad = adapter.switch_provider("core.canvas", "not.installed")
        self.assertFalse(bad.ok)
        self.assertEqual(bad.code, "provider_conflict")
        # 未知服务 / 空目标
        self.assertEqual(adapter.switch_provider("core.unknown", "x").code, "invalid_params")
        self.assertEqual(adapter.switch_provider("core.data", "  ").code, "invalid_params")
        self.assertEqual(adapter.restore_default("core.unknown").code, "invalid_params")
        # 只有返回成功且持久化写入后，快照才变化
        self.assertEqual(self.store.get("core_providers"), None)
        ok = adapter.switch_provider("core.compute", "demo.fake_data")
        self.assertTrue(ok.ok)
        self.assertEqual(adapter.switch_provider("core.compute", "builtin.data").code, "ok")
        self.assertEqual(self.store.get("core_providers"), {})
        ok = adapter.switch_provider("core.shell", "demo.fake_shell")
        self.assertTrue(ok.ok)
        active = {s.service_id: s.active_provider for s in adapter.snapshot()}
        self.assertEqual(active["core.shell"], "demo.fake_shell")
        restored = adapter.restore_default("core.shell")
        self.assertTrue(restored.ok)
        active = {s.service_id: s.active_provider for s in adapter.snapshot()}
        self.assertEqual(active["core.shell"], "builtin.shell")

    def test_quarantined_provider_display_and_blocked_switch(self):
        adapter = self._adapter(
            quarantine={"demo.fake_data": "启动时抛出致命异常"}
        )
        dialog, page = self._open_providers(adapter)
        self.assertIn("已隔离", page.quarantine_labels["core.data"].text())
        self.assertIn("启动时抛出致命异常", page.quarantine_labels["core.data"].text())
        combo = page.combos["core.data"]
        index = combo.findData("demo.fake_data")
        self.assertGreaterEqual(index, 0)
        model_item = combo.model().item(index)
        self.assertIsNotNone(model_item)
        self.assertFalse(model_item.isEnabled())
        receipt = adapter.switch_provider("core.data", "demo.fake_data")
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "provider_quarantined")
        self.assertEqual(self.store.get("core_providers"), None)
        state = {s.service_id: s for s in adapter.snapshot()}["core.data"]
        self.assertEqual(state.quarantined[0].plugin_id, "demo.fake_data")
        dialog.close()
        self.app.processEvents()

    def test_lifecycle_adapter_maps_kernel_status_and_policy_without_importing_kernel(self):
        from bandscope.builtin.shell.provider_settings import LifecycleProviderAdapter

        class _Receipt:
            def __init__(self, ok, code, message):
                self.ok = ok
                self.code = code
                self.message = message

            def to_dict(self):
                return {"ok": self.ok, "code": self.code, "message": self.message}

        class _Policy:
            def __init__(self):
                self.calls = []

            def switch_provider(self, sid, pid, *, ui_confirmed=False, actor="agent", candidates=None):
                self.calls.append(("switch", sid, pid, ui_confirmed, actor, list(candidates or [])))
                if pid == "bad.provider":
                    return _Receipt(False, "provider_quarantined", "已隔离")
                return _Receipt(True, "ok", f"已切换 {sid} -> {pid}")

            def reset_to_default(self, sid, *, ui_confirmed=False, actor="settings_ui"):
                self.calls.append(("reset", sid, ui_confirmed, actor))
                return _Receipt(True, "ok", f"已恢复 {sid}")

        class _Lifecycle:
            def __init__(self):
                self.policy = _Policy()

            def core_service_status(self):
                return [
                    {
                        "service_id": "core.data",
                        "required": True,
                        "default_provider": "builtin.data",
                        "selected_provider": "demo.fake_data",
                        "active_provider": "builtin.data",
                        "quarantined": True,
                        "candidates": ["builtin.data", "demo.fake_data", "bad.provider"],
                    }
                ]

        lifecycle = _Lifecycle()
        adapter = LifecycleProviderAdapter(lifecycle)
        states = list(adapter.snapshot())
        self.assertEqual(len(states), 1)
        state = states[0]
        self.assertEqual(state.active_provider, "demo.fake_data")
        self.assertEqual(state.default_provider, "builtin.data")
        self.assertEqual([c.plugin_id for c in state.candidates], ["builtin.data", "demo.fake_data", "bad.provider"])
        self.assertTrue(state.candidates[0].is_default)
        self.assertTrue(state.candidates[1].quarantined)
        self.assertTrue(state.quarantined[0].plugin_id in {"demo.fake_data", "builtin.data"})

        receipt = adapter.switch_provider("core.data", "bad.provider")
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "provider_quarantined")
        call = lifecycle.policy.calls[-1]
        self.assertEqual(call[0], "switch")
        self.assertEqual(call[3], True)  # ui_confirmed
        self.assertEqual(call[4], "settings_ui")
        self.assertIn("demo.fake_data", call[5])

        ok_receipt = adapter.switch_provider("core.data", "builtin.data")
        self.assertTrue(ok_receipt.ok)
        self.assertEqual(ok_receipt.result["code"], "ok")
        restored = adapter.restore_default("core.data")
        self.assertTrue(restored.ok)
        self.assertEqual(lifecycle.policy.calls[-1], ("reset", "core.data", True, "settings_ui"))

        # 策略不可用时如实返回 plugin_not_loaded
        class _NoPolicyLifecycle:
            def core_service_status(self):
                return []

        missing = LifecycleProviderAdapter(_NoPolicyLifecycle())
        self.assertEqual(list(missing.snapshot()), [])
        self.assertEqual(missing.switch_provider("core.data", "x").code, "plugin_not_loaded")
        self.assertEqual(missing.restore_default("core.data").code, "plugin_not_loaded")

    def test_provider_settings_page_factory_via_settings_extension_point(self):
        # shell 自带的「核心服务提供者」页由 ext.settings_pages 贡献
        specs = self.shell.settings_page_specs()
        page_ids = {spec.page_id for spec in specs}
        self.assertIn("builtin.shell:providers", page_ids)
        self.assertIn("builtin.shell:plugins", page_ids)
        provider_spec = [spec for spec in specs if spec.page_id == "builtin.shell:providers"][0]
        self.assertEqual(provider_spec.category, "anchor:settings.providers")


if __name__ == "__main__":
    unittest.main()
