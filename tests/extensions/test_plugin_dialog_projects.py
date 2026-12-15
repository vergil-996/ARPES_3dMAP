# -*- coding: utf-8 -*-
"""插件管理瘦身：两页、制作目录入口、导入文件夹、来源标识与源码关联动作。"""
from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import QUrl
from PyQt5.QtWidgets import QApplication, QPushButton

from bandscope.app_metadata import APP_VERSION
from bandscope.app.qt_bootstrap import configure_qt_plugin_path
from bandscope.extensions import plugin_dialog as plugin_dialog_module
from bandscope.extensions.api import PluginRecord
from bandscope.extensions.plugin_dialog import (
    ACTIONS_COLUMN,
    SETTINGS_COLUMN,
    PluginManagerPanel,
)
from bandscope.extensions.projects import ProjectStore
from bandscope.extensions.trial import TrialResult
from tests.support.plugins import DEFAULT_ENTRY_SOURCE, manifest_payload

configure_qt_plugin_path()

OFFICIAL_ID = "official_demo"
LOCAL_ID = "local_demo"
AGENT_ID = "agent_demo"
IMPORT_ID = "folder_demo"


class _WindowStub(SimpleNamespace):
    def __init__(self):
        super().__init__()
        self.messages = []

    def _show_message(self, title, text, icon=None):
        self.messages.append((title, text))


class _Manager:
    def __init__(self, root, records):
        self.root = root
        self._records = {record.plugin_id: record for record in records}
        self.registry_error = ""
        self.cleanup_deferred = False

    def plugins(self):
        return [self._records[key] for key in sorted(self._records)]

    def record(self, plugin_id):
        return self._records.get(str(plugin_id))

    def incompatible(self):
        return []


def make_source_folder(directory: Path, plugin_id: str):
    directory.mkdir(parents=True, exist_ok=True)

    def write(name, text):
        path = directory / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))

    write("plugin.json", json.dumps(manifest_payload(plugin_id), ensure_ascii=False))
    write("entry.py", DEFAULT_ENTRY_SOURCE)
    write("README.md", f"# {plugin_id}\n")
    return directory


def action_buttons(panel, plugin_id):
    row = panel._row_for_plugin(plugin_id)
    container = panel.table.cellWidget(row, ACTIONS_COLUMN)
    return {
        button.property("action"): button
        for button in container.findChildren(QPushButton)
    }


class DialogProjectsTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.extensions_root = self.base / "extensions"
        self.projects_root = self.base / "plugin-projects"
        self.store = ProjectStore(
            root=self.projects_root,
            extension_root=self.extensions_root,
            app_version=APP_VERSION,
        )

    def _content_dir(self, plugin_id, version="1.0.0", digest=None):
        digest = digest or "a" * 64
        path = self.extensions_root / "installed" / plugin_id / version / digest
        path.mkdir(parents=True, exist_ok=True)
        (path / "plugin.json").write_text("{}", encoding="utf-8")
        return f"installed/{plugin_id}/{version}/{digest}"

    def _record(self, plugin_id, name, *, source, digest="a" * 64, version="1.0.0"):
        manifest = SimpleNamespace(name=name, capabilities=("opacity_multiplier",), version=version)
        return PluginRecord(
            plugin_id=plugin_id,
            manifest=manifest,
            version=version,
            running=True,
            instance=object(),
            digest=digest,
            path=self._content_dir(plugin_id, version, digest),
            source=source,
        )

    def _panel(self, manager, window=None, **kwargs):
        window = window or _WindowStub()
        panel = PluginManagerPanel(window, SimpleNamespace(manager=manager), **kwargs)
        self.addCleanup(panel.deleteLater)
        self.addCleanup(panel.shutdown)
        return panel, window


class TwoTabAndActionTests(DialogProjectsTestCase):
    def test_two_tabs_sources_actions_and_signal(self):
        official = self._record(
            OFFICIAL_ID, "官方示例",
            source={"kind": "official", "verified": True, "key_id": "test-key"},
        )
        local = self._record(
            LOCAL_ID, "本地示例",
            source={"kind": "local", "verified": False, "accepted_unverified": True},
        )
        agent = self._record(
            AGENT_ID, "本机作品",
            source={"kind": "local", "verified": False, "accepted_unverified": True},
            digest="b" * 64,
        )
        self.store.create(AGENT_ID, files={"entry.py": DEFAULT_ENTRY_SOURCE})
        self.store.record_install(
            AGENT_ID,
            version="1.0.0",
            digest="b" * 64,
            package_sha256="c" * 64,
            fingerprint="fp",
        )
        manager = _Manager(self.extensions_root, [official, local, agent])
        panel, _window = self._panel(manager, project_store=self.store)

        self.assertEqual(
            [panel.tabs.tabText(index) for index in range(panel.tabs.count())],
            ["已安装", "官方插件"],
        )
        self.assertEqual(panel.btn_open_projects.text(), "打开制作目录")
        self.assertEqual(panel.btn_import_folder.text(), "从文件夹导入")
        self.assertEqual(panel.btn_install.text(), "安装插件…")

        rows = {}
        for row in range(panel.table.rowCount()):
            item = panel.table.item(row, 0)
            rows[item.data(0x0100)] = item.text()  # Qt.UserRole
        self.assertIn("官方示例（官方）", rows[OFFICIAL_ID])
        self.assertIn("本地示例（本地导入）", rows[LOCAL_ID])
        self.assertIn("本机作品（Agent 制作）", rows[AGENT_ID])

        official_actions = action_buttons(panel, OFFICIAL_ID)
        self.assertEqual(set(official_actions), {"open_location"})
        local_actions = action_buttons(panel, LOCAL_ID)
        self.assertEqual(set(local_actions), {"open_location"})
        agent_actions = action_buttons(panel, AGENT_ID)
        self.assertEqual(
            set(agent_actions), {"open_location", "open_source", "continue_authoring"}
        )
        self.assertEqual(agent_actions["open_location"].text(), "打开存放位置")
        self.assertEqual(agent_actions["open_source"].text(), "打开源码位置")
        self.assertEqual(agent_actions["continue_authoring"].text(), "继续修改")

        captured = []
        panel.continue_authoring_requested.connect(captured.append)
        with mock.patch.object(plugin_dialog_module.QDesktopServices, "openUrl") as open_url:
            agent_actions["continue_authoring"].click()
            self.assertEqual(captured, [AGENT_ID])
            agent_actions["open_location"].click()
            self.assertEqual(open_url.call_count, 1)
            opened = Path(QUrl(open_url.call_args[0][0]).toLocalFile())
            self.assertEqual(opened.resolve(), (self.extensions_root / agent.path).resolve())

            agent_actions["open_source"].click()
            self.assertEqual(open_url.call_count, 2)
            source_opened = Path(QUrl(open_url.call_args[0][0]).toLocalFile())
            self.assertEqual(source_opened.resolve(), (self.projects_root / AGENT_ID).resolve())

    def test_official_or_unassociated_same_id_project_never_gets_source_actions(self):
        # 制作目录里有同 ID 工程，甚至本地索引有安装记录；但已安装来源是官方，不能关联。
        official = self._record(
            AGENT_ID, "官方同名插件",
            source={"kind": "official", "verified": True, "key_id": "test-key"},
            digest="d" * 64,
        )
        self.store.create(AGENT_ID, files={"entry.py": DEFAULT_ENTRY_SOURCE})
        self.store.record_install(
            AGENT_ID,
            version="1.0.0",
            digest="d" * 64,
            package_sha256="c" * 64,
            fingerprint="fp",
        )
        manager = _Manager(self.extensions_root, [official])
        panel, _window = self._panel(manager, project_store=self.store)
        self.assertIn("（官方）", panel.table.item(0, 0).text())
        self.assertEqual(set(action_buttons(panel, AGENT_ID)), {"open_location"})
        self.assertIsNone(panel._associated_source(AGENT_ID, official))

        # 本地来源但内容摘要和本机安装记录不一致：同样不关联。
        local = self._record(
            AGENT_ID, "外部本地包",
            source={"kind": "local", "verified": False, "accepted_unverified": True},
            digest="e" * 64,
        )
        manager2 = _Manager(self.extensions_root, [local])
        panel2, _window2 = self._panel(manager2, project_store=self.store)
        self.assertIn("（本地导入）", panel2.table.item(0, 0).text())
        self.assertEqual(set(action_buttons(panel2, AGENT_ID)), {"open_location"})

    def test_open_projects_directory_creates_and_opens_root(self):
        manager = _Manager(self.extensions_root, [])
        panel, _window = self._panel(manager, project_store=self.store)
        with mock.patch.object(plugin_dialog_module.QDesktopServices, "openUrl") as open_url:
            panel.btn_open_projects.click()
        self.assertTrue(self.projects_root.is_dir())
        self.assertEqual(open_url.call_count, 1)
        opened = Path(QUrl(open_url.call_args[0][0]).toLocalFile())
        self.assertEqual(opened.resolve(), self.projects_root.resolve())


class ImportFlowTests(DialogProjectsTestCase):
    def test_import_from_folder_copies_and_offers_continue(self):
        source = make_source_folder(self.base / "external" / "folder_demo", IMPORT_ID)
        before = (source / "entry.py").read_bytes()
        manager = _Manager(self.extensions_root, [])
        panel, window = self._panel(manager, project_store=self.store)
        captured = []
        panel.continue_authoring_requested.connect(captured.append)

        with mock.patch.object(
            plugin_dialog_module.QFileDialog,
            "getExistingDirectory",
            return_value=str(source),
        ), mock.patch.object(panel, "offer_imported_project", return_value="continue"):
            panel.btn_import_folder.click()

        info = self.store.get(IMPORT_ID)
        self.assertEqual(panel.last_imported_project.plugin_id, IMPORT_ID)
        self.assertEqual(captured, [IMPORT_ID])
        self.assertEqual((source / "entry.py").read_bytes(), before)
        self.assertTrue((info.path / "entry.py").is_file())

    def test_import_conflict_offers_continue_existing_without_overwrite(self):
        source = make_source_folder(self.base / "external" / "folder_demo", IMPORT_ID)
        manager = _Manager(self.extensions_root, [])
        panel, window = self._panel(manager, project_store=self.store)
        with mock.patch.object(
            plugin_dialog_module.QFileDialog,
            "getExistingDirectory",
            return_value=str(source),
        ), mock.patch.object(panel, "offer_imported_project", return_value="close"):
            panel.btn_import_folder.click()
        self.store.write(
            IMPORT_ID, "README.md", "# 本机修改\n",
            baseline=self.store.digest(IMPORT_ID, "README.md"),
        )

        # 取消：不覆盖已有工程。
        panel.last_imported_project = None
        with mock.patch.object(
            plugin_dialog_module.QFileDialog,
            "getExistingDirectory",
            return_value=str(source),
        ), mock.patch.object(panel, "confirm_continue_existing", return_value=False) as confirm:
            panel.btn_import_folder.click()
        confirm.assert_called_once()
        self.assertEqual(self.store.read(IMPORT_ID, "README.md"), "# 本机修改\n")
        self.assertIsNone(panel.last_imported_project)

        # 继续已有作品：定位已有工程并允许继续修改，仍不覆盖。
        captured = []
        panel.continue_authoring_requested.connect(captured.append)
        with mock.patch.object(
            plugin_dialog_module.QFileDialog,
            "getExistingDirectory",
            return_value=str(source),
        ), mock.patch.object(panel, "confirm_continue_existing", return_value=True), mock.patch.object(
            panel, "offer_imported_project", return_value="continue"
        ):
            panel.btn_import_folder.click()
        self.assertEqual(self.store.read(IMPORT_ID, "README.md"), "# 本机修改\n")
        self.assertEqual(captured, [IMPORT_ID])
        self.assertEqual(panel.last_imported_project.plugin_id, IMPORT_ID)

    def test_import_can_offer_local_trial_without_any_model(self):
        source = make_source_folder(self.base / "external" / "folder_demo", IMPORT_ID)
        manager = _Manager(self.extensions_root, [])
        calls = []

        class _StubTrial:
            def load(self, plugin_id, *, confirm=None, timeout_ms=2000):
                calls.append((plugin_id, callable(confirm)))
                return TrialResult(
                    plugin_id=plugin_id,
                    state="loaded",
                    message="已热加载「folder_demo」1.0.0（仅当前窗口有效）。",
                    version="1.0.0",
                    digest="f" * 64,
                )

        panel, window = self._panel(
            manager, project_store=self.store, trial_manager=_StubTrial()
        )
        with mock.patch.object(
            plugin_dialog_module.QFileDialog,
            "getExistingDirectory",
            return_value=str(source),
        ), mock.patch.object(panel, "offer_imported_project", return_value="trial"):
            panel.btn_import_folder.click()

        self.assertEqual(calls, [(IMPORT_ID, True)])
        self.assertTrue(any("已热加载" in title for title, _text in window.messages))

    def test_import_failure_is_reported_without_crashing(self):
        manager = _Manager(self.extensions_root, [])
        panel, window = self._panel(manager, project_store=self.store)
        bad = self.base / "external" / "empty"
        bad.mkdir(parents=True)
        with mock.patch.object(
            plugin_dialog_module.QFileDialog,
            "getExistingDirectory",
            return_value=str(bad),
        ):
            panel.btn_import_folder.click()
        self.assertTrue(any(title == "导入失败" for title, _text in window.messages), window.messages)
        self.assertIsNone(panel.last_imported_project)


if __name__ == "__main__":
    unittest.main()
