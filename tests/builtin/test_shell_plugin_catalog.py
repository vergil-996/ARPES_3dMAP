# -*- coding: utf-8 -*-
"""builtin.shell 官方目录安装链路与打开安装位置 / 制作目录测试（合成数据，离线）。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from PyQt5.QtWidgets import QApplication, QPushButton

from bandscope.builtin.shell.plugin_manager import (
    CatalogEntryView,
    CatalogSnapshot,
    DefaultPluginAdminBackend,
    InstalledPluginInfo,
    PluginAdminBackend,
    PluginManagerPage,
    catalog_entry_mapping,
    catalog_snapshot_from_mapping,
)
from bandscope.contracts.services import CORE_UPDATES
from bandscope.contracts.ui import CommandReceipt

KERNEL_ADMIN = "kernel.plugin_admin"


def _entry(**overrides):
    data = dict(
        plugin_id="demo.plugin",
        name="演示插件",
        version="1.2.0",
        status="installable",
        status_text="可安装：1.2.0",
        can_install=True,
        signed=True,
        requires_app=">=2.0.0,<3.0.0",
        api_version="2.0",
        package={
            "name": "demo.plugin-1.2.0.bsplugin",
            "url": "https://github.com/example/bandscope/releases/download/v2.0.0/demo.plugin-1.2.0.bsplugin",
            "size": 20,
            "sha256": "a" * 64,
        },
        signature={
            "name": "demo.plugin-1.2.0.bsplugin.sig",
            "url": "https://github.com/example/bandscope/releases/download/v2.0.0/demo.plugin-1.2.0.bsplugin.sig",
            "size": 10,
            "sha256": "b" * 64,
        },
    )
    data.update(overrides)
    return CatalogEntryView(**data)


class _ServiceCtx:
    def __init__(self, services, data_dir):
        self._services = dict(services)
        self.data_dir = str(data_dir)

    def get_service(self, service_id, required=False):
        return self._services.get(service_id)


class _ShellStub:
    def __init__(self, services, data_dir):
        self._ctx = _ServiceCtx(services, data_dir)


class _UpdatesStub:
    def __init__(self, events, *, result=None, error=None):
        self.events = events
        self.result = result
        self.error = error
        self.calls = []

    def download_official_package(self, entry, *, target_dir=""):
        mapping = dict(entry)
        self.calls.append((mapping, target_dir))
        self.events.append(("updates.download", mapping.get("plugin_id"), mapping.get("version")))
        if self.error is not None:
            raise self.error
        return self.result


class _KernelAdminBase:
    def __init__(self, events, *, installed=(), install_result=None):
        self.events = events
        self.installed = list(installed)
        self.install_result = install_result or {
            "ok": True,
            "code": "ok",
            "message": "已安装并激活插件。",
            "result": {"plugin_id": "demo.plugin"},
        }
        self.install_calls = []

    def list_installed(self):
        self.events.append(("kernel.list_installed",))
        return [{"plugin_id": pid, "version": "1.0.0"} for pid in self.installed]

    def _record(self, path, replace):
        self.events.append(("kernel.install_package", str(path), bool(replace)))
        self.install_calls.append((str(path), bool(replace)))
        return self.install_result


class _PlainKernelAdmin(_KernelAdminBase):
    """与当前 R16 内核一致：install_package 不接受 replace 关键字。"""

    def install_package(self, path):
        return self._record(path, False)


class _ReplaceKernelAdmin(_KernelAdminBase):
    def install_package(self, path, *, replace=False):
        return self._record(path, replace)


class CatalogInstallBackendTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.package_file = self.root / "demo.plugin-1.2.0.bsplugin"
        self.package_file.write_bytes(b"FAKE-BSPLUGIN")
        self.events = []

    def _download_ok(self, updates):
        updates.result = {
            "ok": True,
            "code": "ok",
            "message": "",
            "path": str(self.package_file),
            "signature_path": str(self.package_file) + ".sig",
        }
        return updates

    def _backend(self, updates=None, admin=None):
        services = {}
        if updates is not None:
            services[CORE_UPDATES] = updates
        if admin is not None:
            services[KERNEL_ADMIN] = admin
        return DefaultPluginAdminBackend(_ShellStub(services, self.root))

    def test_install_catalog_entry_downloads_then_delegates_install(self):
        updates = self._download_ok(_UpdatesStub(self.events))
        admin = _PlainKernelAdmin(self.events)
        backend = self._backend(updates, admin)
        receipt = backend.install_catalog_entry(_entry())
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(receipt.code, "ok")
        self.assertEqual(receipt.message, "已安装并激活插件。")
        # 下载必须先于任何内核调用，安装由内核 plugin_admin 完成
        self.assertEqual(self.events[0], ("updates.download", "demo.plugin", "1.2.0"))
        self.assertEqual(
            self.events[-1], ("kernel.install_package", str(self.package_file), False)
        )
        self.assertEqual(admin.install_calls, [(str(self.package_file), False)])
        mapping, target_dir = updates.calls[0]
        self.assertEqual(mapping["plugin_id"], "demo.plugin")
        self.assertEqual(mapping["id"], "demo.plugin")
        self.assertEqual(mapping["version"], "1.2.0")
        self.assertTrue(mapping["signed"])
        self.assertEqual(mapping["package"], _entry().package)
        self.assertEqual(mapping["signature"], _entry().signature)
        self.assertEqual(target_dir, "")

    def test_install_catalog_entry_download_failure_reports_honestly(self):
        updates = _UpdatesStub(
            self.events,
            result={
                "ok": False,
                "code": "signature_invalid",
                "message": "插件包验签失败：模拟",
                "path": "",
                "signature_path": "",
            },
        )
        admin = _PlainKernelAdmin(self.events)
        backend = self._backend(updates, admin)
        receipt = backend.install_catalog_entry(_entry())
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "signature_invalid")
        self.assertIn("验签失败", receipt.message)
        self.assertEqual(self.events, [("updates.download", "demo.plugin", "1.2.0")])
        self.assertEqual(admin.install_calls, [])

    def test_install_catalog_entry_download_exception_is_reported(self):
        updates = _UpdatesStub(self.events, error=RuntimeError("模拟断网"))
        admin = _PlainKernelAdmin(self.events)
        backend = self._backend(updates, admin)
        receipt = backend.install_catalog_entry(_entry())
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "download_failed")
        self.assertIn("模拟断网", receipt.message)
        self.assertEqual(admin.install_calls, [])

    def test_install_catalog_entry_requires_updates_and_kernel_admin(self):
        admin = _PlainKernelAdmin(self.events)
        receipt = self._backend(None, admin).install_catalog_entry(_entry())
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "plugin_not_loaded")
        self.assertIn("core.updates", receipt.message)
        self.assertEqual(admin.install_calls, [])

        updates = self._download_ok(_UpdatesStub(self.events))
        receipt = self._backend(updates, None).install_catalog_entry(_entry())
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "plugin_not_loaded")
        self.assertEqual(self.events[0], ("updates.download", "demo.plugin", "1.2.0"))

    def test_install_catalog_entry_uses_replace_when_same_id_installed(self):
        updates = self._download_ok(_UpdatesStub(self.events))
        admin = _ReplaceKernelAdmin(self.events, installed=["demo.plugin"])
        receipt = self._backend(updates, admin).install_catalog_entry(_entry())
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(admin.install_calls, [(str(self.package_file), True)])
        self.assertIn(
            ("kernel.install_package", str(self.package_file), True), self.events
        )
        self.assertLess(
            self.events.index(("updates.download", "demo.plugin", "1.2.0")),
            self.events.index(("kernel.install_package", str(self.package_file), True)),
        )

    def test_install_catalog_entry_falls_back_when_kernel_has_no_replace(self):
        updates = self._download_ok(_UpdatesStub(self.events))
        admin = _PlainKernelAdmin(
            self.events,
            installed=["demo.plugin"],
            install_result={
                "ok": False,
                "code": "file_exists",
                "message": "插件 ID 当前已有活动实例，不能重复安装。",
            },
        )
        receipt = self._backend(updates, admin).install_catalog_entry(_entry())
        self.assertFalse(receipt.ok)
        self.assertEqual(receipt.code, "file_exists")
        self.assertEqual(admin.install_calls, [(str(self.package_file), False)])

    def test_catalog_snapshot_preserves_package_assets_for_install(self):
        fetch_row = {
            "plugin_id": "demo.plugin",
            "name": "演示插件",
            "version": "1.2.0",
            "status": "installable",
            "can_install": True,
            "signed": True,
            "requires_app": ">=2.0.0,<3.0.0",
            "api_version": "2.0",
            "package": dict(_entry().package),
            "signature": dict(_entry().signature),
        }

        class _CatalogUpdates(_UpdatesStub):
            def fetch_official_catalog(self, *, installed_versions=None, refresh=True):
                return {"ok": True, "entries": [fetch_row], "origin": "cache"}

        updates = _CatalogUpdates(self.events)
        self._download_ok(updates)
        admin = _PlainKernelAdmin(self.events)
        backend = self._backend(updates, admin)
        snapshot = backend.catalog_snapshot(refresh=False)
        self.assertEqual(len(snapshot.entries), 1)
        entry = snapshot.entries[0]
        self.assertEqual(entry.package, fetch_row["package"])
        self.assertEqual(entry.signature, fetch_row["signature"])
        self.assertEqual(catalog_entry_mapping(entry)["package"], fetch_row["package"])
        backend.install_catalog_entry(entry)
        mapping, _target_dir = updates.calls[-1]
        self.assertEqual(mapping["package"], fetch_row["package"])
        self.assertEqual(mapping["signature"], fetch_row["signature"])

    def test_catalog_snapshot_excludes_not_in_catalog_entries(self):
        snapshot = catalog_snapshot_from_mapping(
            {
                "ok": True,
                "origin": "cache",
                "entries": [
                    {
                        "plugin_id": "demo.plugin",
                        "name": "演示插件",
                        "version": "1.2.0",
                        "status": "installable",
                        "can_install": True,
                        "signed": True,
                    },
                    {
                        "plugin_id": "local.only",
                        "name": "local.only",
                        "version": "",
                        "status": "not_in_catalog",
                        "can_install": False,
                        "signed": False,
                        "status_text": "官方目录中没有此插件（可能是本地安装或历史包）。",
                    },
                ],
            }
        )
        self.assertEqual([entry.plugin_id for entry in snapshot.entries], ["demo.plugin"])


class _PageBackend(PluginAdminBackend):
    def __init__(self, directory: Path, *, installed=()):
        self.directory = str(directory)
        self.installed = tuple(installed)
        self.calls = []
        self.projects_result = CommandReceipt(
            True, "ok", f"制作工程目录：{self.directory}", result=self.directory
        )
        self.location_result = CommandReceipt(
            True, "ok", f"插件安装位置：{self.directory}", result=self.directory
        )
        self.install_result = CommandReceipt(True, "ok", "已安装。")

    def list_installed(self):
        return self.installed

    def list_projects(self):
        return ()

    def projects_directory(self):
        return self.directory

    def catalog_snapshot(self, *, refresh=False):
        return CatalogSnapshot(ok=True, message="")

    def install_catalog_entry(self, entry):
        self.calls.append(("install_catalog_entry", entry.plugin_id))
        return self.install_result

    def open_projects_directory(self):
        self.calls.append(("open_projects_directory",))
        return self.projects_result

    def open_install_location(self, plugin_id):
        self.calls.append(("open_install_location", plugin_id))
        return self.location_result


class _PageTests(unittest.TestCase):
    app = None

    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def _page(self, backend):
        page = PluginManagerPage(object(), backend=backend)
        self.addCleanup(page.deleteLater)
        return page

    def test_open_projects_directory_opens_successful_receipt_path(self):
        backend = _PageBackend(self.root)
        page = self._page(backend)
        with mock.patch(
            "bandscope.builtin.shell.plugin_manager.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            receipt = page._open_projects_directory()
        self.assertTrue(receipt.ok)
        self.assertIn(("open_projects_directory",), backend.calls)
        self.assertEqual(open_url.call_count, 1)
        url = open_url.call_args[0][0]
        self.assertEqual(Path(url.toLocalFile()).resolve(), self.root.resolve())

    def test_open_projects_directory_missing_path_warns_without_opening(self):
        missing = self.root / "missing-projects"
        backend = _PageBackend(self.root)
        backend.projects_result = CommandReceipt(
            True, "ok", "制作工程目录", result=str(missing)
        )
        page = self._page(backend)
        with mock.patch(
            "bandscope.builtin.shell.plugin_manager.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            receipt = page._open_projects_directory()
        self.assertTrue(receipt.ok)
        self.assertEqual(open_url.call_count, 0)
        self.assertIn("不存在", page.message_label.text())

    def test_open_projects_directory_failed_receipt_does_not_open(self):
        backend = _PageBackend(self.root)
        backend.projects_result = CommandReceipt(
            False, "plugin_not_loaded", "内核插件管理接口未提供。"
        )
        page = self._page(backend)
        with mock.patch(
            "bandscope.builtin.shell.plugin_manager.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            receipt = page._open_projects_directory()
        self.assertFalse(receipt.ok)
        self.assertEqual(open_url.call_count, 0)

    def test_open_install_location_opens_existing_and_warns_missing(self):
        backend = _PageBackend(self.root)
        page = self._page(backend)
        with mock.patch(
            "bandscope.builtin.shell.plugin_manager.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            receipt = page._open_install_location("demo.plugin")
        self.assertTrue(receipt.ok)
        self.assertIn(("open_install_location", "demo.plugin"), backend.calls)
        self.assertEqual(open_url.call_count, 1)
        url = open_url.call_args[0][0]
        self.assertEqual(Path(url.toLocalFile()).resolve(), self.root.resolve())

        missing = self.root / "missing-install"
        backend.location_result = CommandReceipt(
            True, "ok", "插件安装位置", result=str(missing)
        )
        with mock.patch(
            "bandscope.builtin.shell.plugin_manager.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            receipt = page._open_install_location("demo.plugin")
        self.assertTrue(receipt.ok)
        self.assertEqual(open_url.call_count, 0)
        self.assertIn("不存在", page.message_label.text())

    def test_location_button_invokes_backend_and_opens_folder(self):
        installed = (
            InstalledPluginInfo(
                plugin_id="demo.plugin",
                name="演示插件",
                version="1.0.0",
                enabled=True,
            ),
        )
        backend = _PageBackend(self.root, installed=installed)
        page = self._page(backend)
        actions = page.table.cellWidget(0, 4)
        self.assertIsNotNone(actions)
        button = actions.findChild(QPushButton, "pluginLocationButton::demo.plugin")
        self.assertIsNotNone(button)
        with mock.patch(
            "bandscope.builtin.shell.plugin_manager.QDesktopServices.openUrl",
            return_value=True,
        ) as open_url:
            button.click()
            self.app.processEvents()
        self.assertIn(("open_install_location", "demo.plugin"), backend.calls)
        self.assertEqual(open_url.call_count, 1)

    def test_catalog_tab_excludes_local_only_not_in_catalog_entries(self):
        local_only = CatalogEntryView(
            plugin_id="local.only",
            name="local.only",
            version="",
            status="not_in_catalog",
            status_text="官方目录中没有此插件",
            can_install=False,
            signed=False,
        )
        installed = (
            InstalledPluginInfo(
                plugin_id="local.only",
                name="本地插件",
                version="1.0.0",
                enabled=False,
            ),
        )
        backend = _PageBackend(self.root, installed=installed)
        backend.catalog_snapshot = lambda *, refresh=False: CatalogSnapshot(
            ok=True,
            origin="cache",
            entries=(local_only, _entry()),
        )
        page = self._page(backend)
        self.assertEqual(page.table.rowCount(), 1)
        self.assertEqual(page.table.item(0, 0).text(), "本地插件")
        self.assertEqual(page.catalog_table.rowCount(), 1)
        self.assertEqual(page.catalog_table.item(0, 0).text(), "演示插件")
        self.assertEqual([e.plugin_id for e in page.catalog_snapshot.entries], ["demo.plugin"])

        backend.catalog_snapshot = lambda *, refresh=False: CatalogSnapshot(
            ok=True,
            origin="cache",
            entries=(local_only,),
        )
        page._refresh_catalog(force=False)
        self.assertEqual(page.catalog_table.rowCount(), 0)
        self.assertEqual(page.catalog_snapshot.entries, ())
        self.assertEqual(page.catalog_status.text(), "官方目录为空。")


if __name__ == "__main__":
    unittest.main()
