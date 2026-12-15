# -*- coding: utf-8 -*-
"""Agent 窗口会话右键菜单的「导出…」：预览确认后写出一个脱敏压缩包，不上传、不切换会话。"""
import json
import os
import tempfile
import time
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtGui import QContextMenuEvent
from PyQt5.QtWidgets import QApplication, QDialog, QMenu, QWidget

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.sessions import Session, SessionStore, tool_entry
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_dialog import AgentDialog
from bandscope.ui.agent_export_dialog import ExportDialog
from tests.support.agent import MemoryStore

SECRET = "sk-provider-key-0123456789abcdef"


class _NoSources:
    """没有打开任何数据源：Agent 窗口只需要可迭代的列表与活动标识。"""

    active_id = None

    def __iter__(self):
        return iter(())


class _Settings:
    """QSettings 的内存替身：这里只用来记住导出目录。"""

    def __init__(self):
        self.store = {}

    def value(self, key, default=None):
        return self.store.get(key, default)

    def setValue(self, key, value):
        self.store[key] = value


class _Host(QWidget):
    """Agent 窗口的宿主替身：只给配置与数据源列表，不启动主窗口。"""

    def __init__(self, config):
        super().__init__()
        self.agent_config = config
        self.source_manager = _NoSources()


def right_click(dialog, pos):
    """Open the menu at one point of the session list the way the pointer does; None when none opens."""
    dialog.resize(1180, 760)
    QApplication.instance().processEvents()  # lay the list out without showing the window
    viewport = dialog.sessions.viewport()
    opened = []
    with patch.object(QMenu, "exec_", lambda self, *args: opened.append(self)):
        QApplication.sendEvent(viewport, QContextMenuEvent(QContextMenuEvent.Mouse, pos,
                                                           viewport.mapToGlobal(pos)))
    return opened[-1] if opened else None


def row_menu(dialog, row):
    item = dialog.sessions.item(row)
    return right_click(dialog, dialog.sessions.visualItemRect(item).center())


class AgentSessionExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SessionStore(self.root / "sessions")
        providers = MemoryStore()
        providers.save(Provider(ProviderStore.new_id(), "DeepSeek", "https://api.deepseek.com", "deepseek-flash",
                                SECRET))
        models = patch("bandscope.ui.agent_dialog.list_models",
                       lambda key, endpoint, timeout=30: ["deepseek-flash"])
        models.start()
        self.addCleanup(models.stop)
        self.settings = _Settings()
        self.config = AgentConfig(self.settings, store=providers, sessions=self.store)
        self.sessions = [self._save("当前", 0), self._save("另一个", 1)]
        self.host = _Host(self.config)
        self.addCleanup(self.host.close)
        self.panel = panel = AgentDialog(self.host)
        self.addCleanup(panel.close)
        self.done = []
        panel._export_done = self.done.append

    def _save(self, title, index):
        """写入一条带提问、密钥和路径的会话；index 越小越新。"""
        now = time.time()
        session = Session(title=title, created=now - 100 - index, updated=now - index)
        session.entries.append({"kind": "user", "text": f"{title}的问题，密钥 {SECRET}，文件 C:\\Users\\tester\\a.csv"})
        session.entries.append(tool_entry("describe_page", {"page_id": "p"},
                                          {"ok": True, "kind": "3d", "selection_ids": []},
                                          "3d · 0 个选区", "agent", now - index, call_id="call_1", duration=0.5,
                                          turn=0))
        self.store.save(session)
        return session

    def _menu(self, row):
        return row_menu(self.panel, row)

    def wait_until(self, predicate, timeout=5.0):
        app = QApplication.instance()
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            app.processEvents()
            self.panel._tick()
            if predicate():
                return True
            time.sleep(0.01)
        return predicate()

    def test_menu_offers_export_between_rename_and_delete(self):
        self.assertEqual([action.text() for action in self._menu(1).actions()], ["重命名", "导出…", "删除"])

    def test_export_writes_a_redacted_zip_for_the_clicked_row(self):
        target = str(self.root / "out.zip")
        with patch.object(ExportDialog, "exec_",
                          lambda self: (self.note.setPlainText("选错了层"), QDialog.Accepted)[1]), \
                patch("bandscope.ui.agent_dialog.QFileDialog.getSaveFileName", return_value=(target, "")):
            self._menu(1).actions()[1].trigger()
        self.assertTrue(self.wait_until(lambda: bool(self.done)))
        self.assertEqual(self.done, [target])
        self.assertEqual(self.panel.current.title, "当前")
        with zipfile.ZipFile(target) as archive:
            self.assertEqual(archive.namelist(),
                             ["README.txt", "manifest.json", "note.txt", "session.json", "session.md", "tools.json"])
            body = archive.read("session.json").decode("utf-8")
            self.assertNotIn(SECRET, body)
            self.assertNotIn("C:\\Users", body)
            self.assertEqual(json.loads(body)["title"], "另一个")
            self.assertEqual(archive.read("note.txt").decode("utf-8"), "选错了层")
            manifest = json.loads(archive.read("manifest.json").decode("utf-8"))
            self.assertTrue(manifest["note"])
            self.assertEqual(manifest["session"]["tool_calls"], {"describe_page": 1})
        self.assertEqual(self.config.export_directory(), str(self.root))
        self.assertFalse((self.root / "out.zip.tmp").exists())

    def test_cancelling_the_preview_or_the_file_dialog_writes_nothing(self):
        target = str(self.root / "none.zip")
        with patch.object(ExportDialog, "exec_", lambda self: QDialog.Rejected):
            self._menu(1).actions()[1].trigger()
        with patch.object(ExportDialog, "exec_", lambda self: QDialog.Accepted), \
                patch("bandscope.ui.agent_dialog.QFileDialog.getSaveFileName", return_value=("", "")):
            self._menu(1).actions()[1].trigger()
        self.assertEqual(self.done, [])
        self.assertFalse((self.root / "none.zip").exists())
        self.assertEqual(self.config.export_directory(), "")

    def test_export_is_allowed_while_a_turn_runs_but_not_for_an_unsaved_session(self):
        panel = self.panel
        panel._apply_snapshot(dict(panel._snapshot, running=True, state="running"))
        self.assertIsNotNone(self._menu(1))
        panel._apply_snapshot(dict(panel._snapshot, running=False, state="idle"))
        panel.fresh.click()
        self.assertIsNone(self._menu(0))

    def test_a_key_of_an_unsaved_provider_is_masked_too(self):
        other = "sk-unsaved-key-0123456789abcdef"
        session = self._save("未保存", 0)
        session.entries.append({"kind": "user", "text": f"临时密钥 {other}"})
        self.store.save(session)
        self.panel._reload_sessions()
        self.config.set_unsaved(Provider(ProviderStore.new_id(), "临时", "https://api.deepseek.com", "deepseek-flash",
                                         other))
        target = str(self.root / "unsaved.zip")
        with patch.object(ExportDialog, "exec_", lambda self: QDialog.Accepted), \
                patch("bandscope.ui.agent_dialog.QFileDialog.getSaveFileName", return_value=(target, "")):
            self.panel._export_session(session)
        self.assertTrue(self.wait_until(lambda: bool(self.done)))
        with zipfile.ZipFile(target) as archive:
            body = archive.read("session.json").decode("utf-8")
        self.assertNotIn(other, body)
        self.assertIn("<密钥>", body)

    def test_preview_is_redacted_and_the_bundle_matches_it(self):
        session = self.sessions[1]
        dialog = ExportDialog(session, secrets=[SECRET])
        preview = dialog.preview.toPlainText()
        self.assertNotIn(SECRET, preview)
        self.assertNotIn("C:\\Users", preview)
        self.assertIn("另一个", preview)
        bundle = dialog.bundle()
        self.assertEqual(bundle.manifest["session"]["id"], session.id)
        self.assertEqual(bundle.text("note.txt"), "")


if __name__ == "__main__":
    unittest.main()
