"""Storage settings interactions with the real kernel service and isolated roots."""
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QDialog

from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.shell.storage_page import CleanupPreview, StoragePage
from bandscope.core import i18n
from bandscope.kernel.lifecycle import KernelRuntime
from bandscope.kernel.storage_location import Locations


class StorageSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication(sys.argv[:1])

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.account = Locations(self.root / "Program", legacy=self.root / "old", state=self.root / "config")
        with self.account.exclusive():
            self.account.enter()
            for kind in ("data", "cache"):
                self.account.select(kind, self.account.default(kind))
        paths = self.account.paths()
        self.kernel = KernelRuntime(data_root=paths.data, storage_paths=paths)
        self.kernel._register_kernel_services()
        self.old = self.account.legacy / "updates"
        self.old.mkdir(parents=True)
        for patch_version in range(3, 6):
            (self.old / f"BandScope-2.0.{patch_version}-Windows-x64-NVIDIA-Setup.exe").write_bytes(b"123")
        self.shell = self.kernel.activate_plugin_object(
            ShellPlugin(), plugin_id="builtin.shell",
            directory=Path(__file__).resolve().parents[2] / "bandscope/builtin/shell",
        )
        self.dialog = self.shell.plugin.service._open_settings_dialog("builtin.shell:storage")
        self.page = self.dialog.page_widget("builtin.shell:storage")
        self.assertIsInstance(self.page, StoragePage)
        self._wait()

    def _wait(self):
        for _ in range(300):
            QTest.qWait(10)
            if not self.page._busy:
                return
        self.fail("storage task did not finish")

    def tearDown(self):
        self.dialog.close()
        self.kernel.shutdown()
        self.account.close()
        self.app.processEvents()
        self.tmp.cleanup()

    def test_legacy_selection_and_category_cleanup(self):
        page = self.page
        self.assertTrue(page.quick.isEnabled(), page.status.text())
        self.assertEqual(len(page._snapshot["items"]), 3)
        preview = CleanupPreview(page._snapshot["items"], page)
        self.assertFalse(preview.submit.isEnabled())
        self.assertEqual(preview.keys, [])
        preview.table.topLevelItem(0).setCheckState(0, Qt.Checked)
        self.assertEqual(len(preview.keys), 1)
        self.assertIn("3 B", preview.summary.text())
        self.assertTrue(preview.submit.isEnabled())
        preview.reject()
        page.usage.setCurrentItem(page.usage.findItems("旧版安装包", Qt.MatchExactly)[0])
        self.assertTrue(page.by_group.isEnabled())

        def choose(dialog):
            dialog.table.topLevelItem(0).setCheckState(0, Qt.Checked)
            return QDialog.Accepted

        with patch.object(CleanupPreview, "exec_", choose):
            page.by_group.click()
        self._wait()
        self.assertEqual(len(list(self.old.iterdir())), 2)
        self.assertIn("已处理 1 项", page.status.text())

    def test_migration_scheduled_only_after_confirmation(self):
        dest = self.root / "target"
        dest.mkdir()
        page = self.page
        with patch("bandscope.builtin.shell.storage_page.QFileDialog.getExistingDirectory",
                   return_value=str(dest)), patch("bandscope.builtin.shell.storage_page._confirm",
                                                 side_effect=[False, True]):
            page._move("data")
            self._wait()
            self.assertFalse(self.account.config.get("pending"))
            page._move("data")
            self._wait()
        self.assertIn(str(dest), page.note.text())
        self.assertEqual(self.account.config["pending"]["target"], str(dest))
        self.assertEqual(self.account.check_active(), self.account.default("data"))
        self.assertFalse(list(dest.iterdir()))

    def test_storage_switch_preserves_group_ids_paths_and_checked_rows(self):
        page = self.page
        service = self.shell.plugin.service
        previous = i18n.language_preference()
        self.addCleanup(i18n.set_language, previous)
        literal = str(self.root / "取消" / "测试_{v1}")
        snapshot = page._snapshot
        snapshot["locations"]["旧版安装包"] = [literal]
        preview = CleanupPreview(snapshot["items"], page)
        preview.table.topLevelItem(0).setCheckState(0, Qt.Checked)
        checked = list(preview.keys)
        page._display(snapshot, [{"id": "history", "source": literal, "offline": True}])
        row = page.usage.findItems("旧版安装包", Qt.MatchExactly)[0]
        page.usage.setCurrentItem(row)
        page._differences([{"relative": "取消", "status": "identical", "reason": "两端与迁移记录相符。",
                            "size": 5, "removable": True, "recoverable": True}])
        history_item = page.history.topLevelItem(0)
        history_item.setCheckState(0, Qt.Checked)
        try:
            for code, group, state, selection in (
                ("de", "Ältere Installationspakete", "Identisch geprüft", "ausgewählt"),
                ("en", "Previous installers", "Verified identical", "selected"),
                ("zh", "旧版安装包", "已验证一致", "选中"),
            ):
                with self.subTest(code=code):
                    service.set_language(code)
                    self.assertEqual(row.text(0), group)
                    self.assertEqual(row.data(0, Qt.UserRole), "旧版安装包")
                    self.assertTrue(page.by_group.isEnabled())
                    with patch.object(page, "_preview") as handle:
                        page._category()
                        handle.assert_called_once_with("旧版安装包")
                    self.assertEqual(page.folder_hint.text(), literal)
                    self.assertIn(literal, page.locations.itemText(0))
                    self.assertEqual(page.locations.itemData(0)["source"], literal)
                    self.assertEqual(history_item.text(0), "取消")
                    self.assertEqual(history_item.text(1), state)
                    self.assertEqual(history_item.checkState(0), Qt.Checked)
                    self.assertEqual(preview.keys, checked)
                    self.assertEqual(preview.table.topLevelItem(0).text(1), group)
                    self.assertIn(selection, preview.summary.text())
        finally:
            service.set_language(previous)
            preview.reject()

    def test_migration_confirmation_preserves_paths_and_all_counts(self):
        page = self.page
        service = self.shell.plugin.service
        previous = i18n.language_preference()
        dest = self.root / "用户数据_{v5}"
        dest.mkdir()
        try:
            with patch("bandscope.builtin.shell.storage_page.QFileDialog.getExistingDirectory",
                       return_value=str(dest)), patch("bandscope.builtin.shell.storage_page._confirm",
                                                     return_value=False) as confirm:
                for code, notice in (("de", "Verfügbarer Platz"), ("en", "Available space"),
                                     ("zh", "可用空间")):
                    with self.subTest(code=code):
                        service.set_language(code)
                        page._move("data")
                        self._wait()
                        message = confirm.call_args.args[2]
                        self.assertIn(str(dest), message)
                        self.assertIn(str(self.account.default("data")), message)
                        self.assertIn(notice, message)
                        self.assertNotIn("{v7}", message)
                        self.assertFalse(self.account.config.get("pending"))
        finally:
            service.set_language(previous)
