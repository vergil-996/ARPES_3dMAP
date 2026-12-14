# -*- coding: utf-8 -*-
"""个人插件面板：清单、启停、默认版本、差异、删除拒绝与单独升级算法绑定。

升级部分用一个不执行 Python 的固定算法替身：v1 与 v2 的数值不同，升级并发布后运行得到
v2 的结果，回退后又得到 v1 的结果。全部在离屏窗口上运行。
"""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication

from bandscope.agent.personal import PersonalLibrary
from bandscope.app import agent_flows
from bandscope.app.agent_memory import TaskMemory
from bandscope.app.agent_operations import AgentSession
from bandscope.core.crop_model import CropSelection
from bandscope.extensions.personal_panel import PersonalPanel
from bandscope.extensions.plugin_dialog import PluginManagerPanel
from bandscope.extensions.plugin_manager import PluginManager
from tests.support.agent_reference import SELECTIONS, read_csv, write_source
from tests.support.view_recipe import control_window

STAND_IN_X = np.linspace(-1.0, 1.0, 5)


def stand_in(declaration, revision, params, target, window=None):
    """Fixed action per algorithm version; no library Python is executed."""
    scale = {1: 1.0, 2: 2.0}[revision["version"]]
    label = f"背景扣除 v{revision['version']}"
    return [{"name": "curve", "kind": "curve_1d", "label": label, "unit": "a.u.",
             "axis_unit": "", "axis2_unit": "", "labels": [label], "x_label": "kx", "y_label": "",
             "arrays": {"x": STAND_IN_X, "y": scale * STAND_IN_X + 1.0},
             "summary": {"x": {"shape": [5]}, "y": {"shape": [5]}}}]


def algorithm(source):
    return {"schema": 1, "kind": "algorithm", "name": "背景扣除", "description": "", "parameters": [],
            "inputs": ["source", "page"],
            "outputs": [{"name": "curve", "kind": "curve_1d", "unit": "a.u."}], "source": source}


def bound_flow(name, version, digest, filename):
    return {"schema": 1, "kind": "flow", "name": name, "description": "", "parameters": [],
            "inputs": ["source", "page", "directory"], "writes": ["page", "directory"], "outputs": [],
            "steps": [
                {"id": "sub", "action": f"library:bgsub@{version}", "digest": digest,
                 "args": {"source_id": "$source", "page_id": "$page"}},
                {"id": "result", "action": "describe_page",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id"}},
                {"id": "csv", "action": "export_1d",
                 "args": {"source_id": "$source", "page_id": "$sub.result_page_id",
                          "revision": "$result.revision", "kind": "data", "fmt": "csv",
                          "filename": filename, "request_id": "$run.csv"}},
            ]}


def seed(library):
    """bgsub v1 (usable), v2 (usable, default) and flow-a bound to v1."""
    first = library.save_draft("bgsub", "algorithm", algorithm("x = 1"), name="背景扣除")
    second = library.save_draft("bgsub", "algorithm", algorithm("x = 2"), name="背景扣除")
    library.mark_usable("bgsub", first.version, {})
    library.mark_usable("bgsub", second.version, {})
    flow = library.save_draft("flow-a", "flow",
                              bound_flow("流程 A", first.version, first.digest, "a.csv"),
                              name="流程 A")
    library.mark_usable("flow-a", flow.version, {})
    return first, second, flow


def select_entry(test, panel, plugin_id):
    for row in range(panel.entries_table.rowCount()):
        if panel.entries_table.item(row, 0).data(Qt.UserRole) == plugin_id:
            panel.entries_table.selectRow(row)
            panel._entry_changed()
            return
    test.fail(f"{plugin_id} 不在列表里")


def select_revision(test, panel, version):
    for row in range(panel.revisions.rowCount()):
        if panel.revisions.item(row, 0).data(Qt.UserRole) == version:
            panel.revisions.selectRow(row)
            panel._update_buttons()
            return
    test.fail(f"v{version} 不在修订表里")


class PersonalPanelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.library = PersonalLibrary(self.root / "personal")
        self.first, self.second, self.flow = seed(self.library)
        self.library.save_draft("draft-only", "flow",
                                bound_flow("草案流程", self.first.version, self.first.digest, "b.csv"),
                                name="草案流程")
        self.panel = PersonalPanel(None, library=self.library)
        self.addCleanup(self.panel.shutdown)

    def test_rows_show_the_manifest_and_the_library_root(self):
        panel = self.panel
        self.assertIn(str(self.library.root), panel.location.text())
        self.assertEqual(panel.entries_table.columnCount(), 6)
        self.assertEqual([panel.entries_table.horizontalHeaderItem(index).text() for index in range(6)],
                         ["标识", "类型", "名称", "默认版本", "启用", "修订"])
        rows = {}
        for row in range(panel.entries_table.rowCount()):
            values = tuple(panel.entries_table.item(row, column).text() for column in range(6))
            rows[values[0]] = values
        self.assertEqual(sorted(rows), ["bgsub", "draft-only", "flow-a"])
        self.assertEqual(rows["bgsub"], ("bgsub", "算法", "背景扣除", "v2", "启用", "2"))
        self.assertEqual(rows["flow-a"], ("flow-a", "流程", "流程 A", "v1", "启用", "1"))
        self.assertEqual(rows["draft-only"][3], "—")
        select_entry(self, panel, "bgsub")
        panel.btn_refresh.click()  # 刷新按钮不会把 checked 当成选中标识
        self.assertEqual(panel.selected_id(), "bgsub")
        self.assertEqual(panel.revisions.rowCount(), 2)
        self.assertEqual([panel.revisions.item(row, 0).text() for row in range(2)], ["v1", "v2"])
        self.assertEqual(panel.revisions.item(1, 1).text(), "可用")

    def test_toggle_changes_what_both_entry_points_can_use(self):
        panel = self.panel
        select_entry(self, panel, "bgsub")
        self.assertEqual(panel.btn_toggle.text(), "停用")
        panel.on_toggle()
        self.assertFalse(self.library.entry("bgsub").enabled)
        self.assertNotIn("library:bgsub", [item["action_id"] for item in self.library.actions()])
        self.assertEqual(panel.btn_toggle.text(), "启用")
        self.assertIn("已停用", panel.message)
        panel.on_toggle()
        self.assertTrue(self.library.entry("bgsub").enabled)
        self.assertIn("library:bgsub", [item["action_id"] for item in self.library.actions()])

    def test_set_default_needs_a_usable_enabled_revision(self):
        panel = self.panel
        select_entry(self, panel, "bgsub")
        select_revision(self, panel, 1)
        self.assertTrue(panel.btn_default.isEnabled())
        panel.on_default()
        self.assertEqual(self.library.entry("bgsub").default_version, 1)
        self.assertIn("默认版本已指向 v1", panel.message)
        # 默认版本本身不能再设为默认。
        select_revision(self, panel, 1)
        self.assertFalse(panel.btn_default.isEnabled())
        # 停用的修订不能设为默认版本。
        self.library.set_revision_enabled("bgsub", 2, False)
        panel.refresh(select="bgsub")
        select_revision(self, panel, 2)
        self.assertFalse(panel.btn_default.isEnabled())
        self.assertIn("可用且启用", panel.btn_default.toolTip())
        # 草案修订同样不能设为默认版本。
        select_entry(self, panel, "draft-only")
        self.assertFalse(panel.btn_default.isEnabled())
        self.assertEqual(self.library.entry("draft-only").default_version, None)

    def test_diff_shows_which_field_and_step_changed(self):
        panel = self.panel
        select_entry(self, panel, "bgsub")
        panel.diff_from.setCurrentIndex(panel.diff_from.findData(1))
        panel.diff_to.setCurrentIndex(panel.diff_to.findData(2))
        self.assertTrue(panel.btn_diff.isEnabled())
        panel.on_diff()
        self.assertIn("bgsub：v1 → v2", panel.last_diff)
        self.assertIn("source", panel.last_diff)
        self.assertIn("x = 1", panel.last_diff)
        self.assertIn("x = 2", panel.last_diff)
        self.assertEqual(panel.diff_view.toPlainText(), panel.last_diff)

    def test_a_referenced_revision_is_refused_and_an_unused_draft_is_removed(self):
        panel = self.panel
        panel.confirm = lambda _text: True
        select_entry(self, panel, "bgsub")
        select_revision(self, panel, 1)
        panel.on_delete()
        self.assertIn("仍被流程引用", panel.message)
        self.assertIn("flow-a", panel.message)
        self.assertEqual([revision.version for revision in self.library.entry("bgsub").revisions], [1, 2])

        extra = self.library.save_draft("extra", "algorithm", algorithm("y = 1"))
        self.library.mark_usable("extra", extra.version, {})
        spare = self.library.save_draft("extra", "algorithm", algorithm("y = 2"))
        self.assertEqual(spare.state, "draft")
        panel.refresh(select="extra")
        select_revision(self, panel, 2)
        panel.on_delete()
        self.assertEqual([revision.version for revision in self.library.entry("extra").revisions], [1])
        self.assertIn("已删除 extra v2", panel.message)

    def test_without_a_library_the_panel_explains_itself(self):
        panel = PersonalPanel(None)
        self.addCleanup(panel.shutdown)
        self.assertIn("未接入", panel.location.text())
        self.assertFalse(panel.btn_run.isEnabled())
        self.assertFalse(panel.btn_toggle.isEnabled())
        self.assertIn("没有可用的个人插件库", panel.message)


class PersonalPanelUpgradeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.window = window = control_window()
        self.addCleanup(window.close)
        self.assertTrue(window.load_data(str(write_source(self.root / "source.npz", "A"))))
        window.core.source_identity.future.result(timeout=15)
        self.source_id = window.source_manager.active_id
        self.home = window.left_workspace.current_spec().page_id
        for bounds in SELECTIONS:
            window.selection_controller.page_selections.add(
                self.home, CropSelection("3d", ("X", "Y", "E"), bounds))
        self.library = PersonalLibrary(self.root / "personal")
        window._personal_library = self.library
        self.first, self.second, self.flow = seed(self.library)
        agent_flows.register_runner("bgsub", stand_in)
        self.addCleanup(agent_flows.unregister_runner, "bgsub")
        self.panel = PersonalPanel(None, window=window, library=self.library)
        self.addCleanup(self.panel.shutdown)

    def run_flow(self, tag):
        directory = self.root / f"out-{tag}"
        directory.mkdir()
        session = AgentSession(self.window, [self.source_id], directory, mode="always",
                               memory=TaskMemory())
        result = session.call("run_plugin_action", {
            "action_id": "library:flow-a", "source_id": self.source_id, "page_id": self.home,
            "request_id": f"run-{tag}"})
        self.assertTrue(result["ok"], result)
        return read_csv(directory / "a.csv")[1][:, 0]

    def test_a_disabled_dependency_is_reported_in_the_run_panel(self):
        library = self.library
        library.set_revision_enabled("bgsub", 1, False)
        select_entry(self, self.panel, "flow-a")
        dialog = self.panel.on_run()
        self.assertIsNotNone(dialog)
        self.addCleanup(dialog.close)
        out = self.root / "out-blocked"
        out.mkdir()
        dialog.directory_edit.setText(str(out))
        dialog.page.setCurrentIndex(dialog.page.findData(self.home))
        dialog.confirm = lambda _text: True
        before = len(self.window.source_manager.get(self.source_id).page_ids)
        result = dialog.run()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error_code"], "dependency_unavailable")
        self.assertIn("已停用", dialog.summary.text())
        self.assertIn("sub", dialog.summary.text())
        self.assertEqual(len(self.window.source_manager.get(self.source_id).page_ids), before)
        self.assertEqual(list(out.iterdir()), [])
        self.assertFalse(dialog.retry_button.isEnabled())

    def test_upgrading_the_binding_publishes_the_new_version_and_rolls_back(self):
        panel, library = self.panel, self.library
        np.testing.assert_allclose(self.run_flow("before"), STAND_IN_X + 1.0)
        select_entry(self, panel, "flow-a")
        candidates = panel.upgrade_candidates()
        self.assertEqual([(item["plugin_id"], item["version"], item["target"], item["usable"])
                          for item in candidates], [("bgsub", 1, 2, True)])
        result = panel.upgrade_binding("bgsub", confirm=lambda _text: True)
        self.assertEqual((result["ok"], result["reason"], result["version"]), (True, "published", 2))
        self.assertIn("~ sub：library:bgsub@1 → library:bgsub@2", panel.last_diff)
        self.assertEqual(library.default("flow-a").version, 2)
        self.assertEqual(library.dependencies("flow-a", 1), (("bgsub", 1, self.first.digest),))
        self.assertEqual(library.dependencies("flow-a", 2), (("bgsub", 2, self.second.digest),))
        np.testing.assert_allclose(self.run_flow("after"), 2.0 * STAND_IN_X + 1.0)
        # 回退：把默认版本指回旧修订，运行又回到 v1 的结果。
        select_entry(self, panel, "flow-a")
        select_revision(self, panel, 1)
        self.assertTrue(panel.btn_default.isEnabled())
        panel.on_default()
        self.assertEqual(library.default("flow-a").version, 1)
        np.testing.assert_allclose(self.run_flow("rolled-back"), STAND_IN_X + 1.0)

    def test_a_cancelled_upgrade_keeps_the_old_default(self):
        panel, library = self.panel, self.library
        select_entry(self, panel, "flow-a")
        result = panel.upgrade_binding("bgsub", confirm=lambda _text: False)
        self.assertEqual((result["ok"], result["reason"], result["removed"]), (False, "cancelled", True))
        self.assertEqual(library.default("flow-a").version, 1)
        self.assertEqual([revision.version for revision in library.entry("flow-a").revisions], [1])
        self.assertIn("已取消升级", panel.message)
        np.testing.assert_allclose(self.run_flow("cancelled"), STAND_IN_X + 1.0)

    def test_run_opens_the_host_panel_and_keeps_algorithms_closed(self):
        select_entry(self, self.panel, "flow-a")
        dialog = self.panel.on_run()
        self.assertIsNotNone(dialog)
        self.addCleanup(dialog.close)
        self.assertIs(dialog.parent(), self.panel)
        self.assertEqual(dialog.current_action()["plugin_id"], "flow-a")
        self.assertTrue(dialog.trial_button.isEnabled() and dialog.run_button.isEnabled())
        # The algorithm gets its standard parameter panel, with execution closed.
        select_entry(self, self.panel, "bgsub")
        closed = self.panel.on_run()
        self.assertIsNotNone(closed)
        self.addCleanup(closed.close)
        self.assertEqual(closed.current_action()["plugin_id"], "bgsub")
        self.assertFalse(closed.trial_button.isEnabled() or closed.run_button.isEnabled())
        self.assertIn("执行未开放", closed.note.text())
        self.assertIsNone(closed.run())
        self.assertIn("执行未开放", closed.summary.text())

    def test_an_algorithm_without_a_usable_default_version_blocks_the_upgrade(self):
        panel, library = self.panel, self.library
        library.set_revision_enabled("bgsub", self.second.version, False)
        select_entry(self, panel, "flow-a")
        self.assertFalse(panel.upgrade_candidates()[0]["usable"])
        result = panel.upgrade_binding("bgsub", confirm=lambda _text: True)
        self.assertEqual((result["ok"], result["reason"]), (False, "dependency_unavailable"))
        self.assertIn("没有可用且启用的默认版本", panel.message)
        self.assertEqual(library.default("flow-a").version, 1)
        self.assertEqual([revision.version for revision in library.entry("flow-a").revisions], [1])


class PluginDialogTabTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_the_personal_tab_sits_beside_the_other_three(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        manager = PluginManager(root=root / "extensions")
        self.addCleanup(manager.shutdown)
        manager.startup()
        library = PersonalLibrary(root / "personal")
        library.mark_usable("bgsub", library.save_draft("bgsub", "algorithm", algorithm("x = 1")).version, {})
        window = SimpleNamespace()
        window._personal_library = library
        panel = PluginManagerPanel(window, SimpleNamespace(manager=manager))
        self.addCleanup(panel.shutdown)
        self.assertEqual([panel.tabs.tabText(index) for index in range(panel.tabs.count())],
                         ["已安装", "官方插件", "开发中", "个人插件"])
        panel.tabs.setCurrentWidget(panel.personal_tab)
        self.assertIs(panel.tabs.currentWidget(), panel.personal_tab)
        self.assertTrue(panel.installed_buttons.isHidden())
        self.assertIn(str(library.root), panel.personal_tab.location.text())
        self.assertEqual(panel.personal_tab.entries_table.rowCount(), 1)
        panel.tabs.setCurrentIndex(0)
        self.assertFalse(panel.installed_buttons.isHidden())


if __name__ == "__main__":
    unittest.main()
