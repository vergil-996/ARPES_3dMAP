"""同名作品与使用范围的本地交互。仅使用临时工程、空模型列表和离屏控件。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from PyQt5 import QtCore, QtWidgets

from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.runtime import AgentRuntime


class AuthoringDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.access = SimpleNamespace(channel=lambda: "manual", describe=lambda pid: {})
        ctx = SimpleNamespace(
            data_dir=root, settings_store=lambda: None, contributions=lambda _: (),
            get_service=lambda key, required=False: self.access if key == "kernel.action_access" else None,
            publish=lambda *args, **kwargs: None,
        )
        self.runtime = AgentRuntime(ctx, provider_store=SimpleNamespace(list=lambda: ([], None)))
        self.addCleanup(self.runtime.close)
        self.projects = self.runtime.projects
        for pid, description in (("lab_mean", "显示平均值"), ("lab_sum", "显示积分")):
            path = self.projects.root / pid
            path.mkdir(parents=True)
            manifest = {
                "manifest_version": 2, "id": pid, "name": "能谱工具", "description": description,
                "version": "0.1.0", "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0",
                "entry_point": "entry:Plugin",
                "contributes": {"agent_tools": [f"{pid}:run"]},
                "action_access": {"version": 1, "actions": {}},
            }
            (path / "plugin.json").write_text(json.dumps(manifest), encoding="utf-8")
            (path / "entry.py").write_text("class Plugin: pass", encoding="utf-8")
        self.dialog = AgentDialog(self.runtime)
        self.addCleanup(self._close_dialog)
        self.controller = self.dialog.controller

    def _close_dialog(self):
        self.dialog.close()
        self.dialog.deleteLater()
        QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)

    def test_sidebar_uses_preview_source_and_time_and_binds_the_clicked_copy(self):
        self.dialog.show()
        self.app.processEvents()
        rows = {row["project"]["project_id"]: row for row in self.dialog._recent_rows}
        for pid, preview in (("lab_mean", "显示平均值"), ("lab_sum", "显示积分")):
            item = rows[pid]["item"]
            self.assertIn("能谱工具", item.text(0))
            self.assertIn(preview, item.text(0))
            self.assertNotIn(pid, item.text(0))
            self.assertIn(rows[pid]["project"]["source_label"], item.text(0))
            self.assertRegex(item.text(0), r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}")
            self.assertIn("来源", item.toolTip(0))
            self.assertIn("预览", item.toolTip(0))
            self.assertGreater(self.dialog.project_tree.visualItemRect(item).height(),
                               2 * self.dialog.project_tree.fontMetrics().height())
        self.dialog._on_project_double_clicked(rows["lab_sum"]["item"])
        self.assertEqual(self.dialog.controller.session.project_id, "lab_sum")
        self.assertIn("显示积分", self.dialog.project_chip.toolTip())

    def test_context_menu_keeps_original_snapshot_until_click(self):
        self.dialog.show()
        self.app.processEvents()
        row = next(r for r in self.dialog._recent_rows if r["project"]["project_id"] == "lab_mean")
        pos = self.dialog.project_tree.visualItemRect(row["item"]).center()
        menu = self.dialog._project_menu_for(pos)
        (self.projects.root / "lab_mean" / "entry.py").write_text("class Plugin: value = 2", encoding="utf-8")
        self.dialog._sync_projects(force=True)
        next(action for action in menu.actions() if action.text() == "新建会话").trigger()
        self.assertIs(self.controller, self.dialog.controller)
        self.assertFalse(self.controller.session.project_id)
        self.assertEqual(self.dialog._last_hint_code, "project_changed")

    def test_version_or_source_change_blocks_selection_even_if_digest_matches(self):
        current = self.projects.summary("lab_mean")
        for change in ({"version": "9.0.0"}, {"source_label": "另一份导入作品"}):
            with self.subTest(change=change), patch.object(self.projects, "summary", return_value={**current, **change}):
                self.assertFalse(self.dialog._open_project_recent_session("lab_mean"))
                self.assertFalse(self.controller.session.project_id)
                self.assertEqual(self.dialog._last_hint_code, "project_changed")

    def _scope_card(self):
        project = self.projects.summary("lab_sum")
        project["action_scopes"] = {
            "sum": {"title": "计算<b>积分</b>", "scope": "manual", "editable": True, "selected": "manual"}
        }
        card = {"kind": "plugin", "card_id": "p", "project_id": "lab_sum", "project": project, "status": "open"}
        self.controller.cards["p"] = card
        self.write = Mock(return_value={"ok": True, "message": "已保存，请重新试用。"})
        self.refresh = Mock()
        self.projects.set_action_scope = self.write
        self.controller.refresh_plugin_card = self.refresh
        return card

    def test_scope_menu_needs_manual_confirmation_and_reads_back_after_write(self):
        card = self._scope_card()
        widget = self.dialog._make_session_card(card, True, self.dialog)
        menu = widget.scope_buttons["sum"].menu()
        external = next(a for a in menu.actions() if a.data() == "external")
        box = QtWidgets.QMessageBox
        prompts = []

        def respond(prompt):
            prompts.append((prompt.text(), prompt.informativeText(), prompt.textFormat(),
                            prompt.standardButton(prompt.defaultButton())))
            return box.No if len(prompts) == 1 else box.Yes

        with patch.object(box, "exec_", respond):
            external.trigger()
            self.write.assert_not_called()
            external.trigger()
        self.assertEqual(len(prompts), 2)
        text, detail, fmt, default = prompts[0]
        self.assertIn("计算<b>积分</b>", text)
        self.assertIn("外部助手", text)
        self.assertIn("重新检查", detail)
        self.assertEqual((fmt, default), (QtCore.Qt.PlainText, box.No))
        self.write.assert_called_once_with("lab_sum", "sum", "external",
                                           baseline=card["project"]["digest"], access=self.access)
        self.refresh.assert_called_once_with("p")
        self.assertIn("重新试用", self.dialog.send_hint.text())

    def test_confirmation_cannot_authorize_a_changed_card_or_an_assistant_call(self):
        card = self._scope_card()
        box = QtWidgets.QMessageBox
        for channel in ("external", "internal"):
            self.access.channel = lambda: channel
            with patch.object(box, "exec_") as prompt:
                result = self.dialog._dispatch("plugin_scope", "p", "sum", "external")
                self.assertEqual(result["error_code"], "not_authorized")
                prompt.assert_not_called()
        self.access.channel = lambda: "manual"

        def change_card(prompt):
            card["project"]["digest"] = "new"
            return box.Yes

        with patch.object(box, "exec_", change_card):
            result = self.dialog._dispatch("plugin_scope", "p", "sum", "external")
        self.assertEqual(result["error_code"], "stale_instance")
        self.write.assert_not_called()

    def test_failed_scope_write_rereads_effective_state(self):
        self._scope_card()
        self.write.return_value = {"ok": False, "error_code": "project_changed", "message": "请核对修改。"}
        with patch.object(QtWidgets.QMessageBox, "exec_", return_value=QtWidgets.QMessageBox.Yes):
            result = self.dialog._dispatch("plugin_scope", "p", "sum", "internal")
        self.assertFalse(result["ok"])
        self.refresh.assert_called_once_with("p")
        self.assertEqual(self.dialog.send_hint.text(), "请核对修改。")

    def test_saved_choice_is_pending_until_reloaded_and_conflict_rereads_disk(self):
        pid, action = "lab_sum", "lab_sum:run"
        live = {"title": "计算积分", "scope": "manual", "declared": "manual"}
        self.access.describe = lambda _: {action: dict(live)}
        self.controller._maybe_plugin_card("check_project", {"project_id": pid}, {"ok": True})
        self.dialog.refresh_all()
        card_id, = self.controller.cards
        card = self.controller.cards[card_id]
        before = card["project"]["digest"]
        menu = self.dialog._feed_cards[card_id].scope_buttons[action].menu()
        manifest = self.projects.root / pid / "plugin.json"
        box = QtWidgets.QMessageBox
        with patch.object(box, "exec_", return_value=box.Yes):
            next(a for a in menu.actions() if a.data() == "internal").trigger()
        self.assertEqual(json.loads(manifest.read_text(encoding="utf-8"))["action_access"]["actions"],
                         {action: "internal"})
        row = card["project"]["action_scopes"][action]
        self.assertEqual((row["scope"], row["selected"], row["pending"]), ("manual", "internal", True))
        self.assertNotEqual(before, card["project"]["digest"])
        saved = manifest.read_bytes()

        def edit_during_prompt(prompt):
            (manifest.parent / "entry.py").write_text("class Plugin: value = 4", encoding="utf-8")
            return box.Yes

        with patch.object(box, "exec_", edit_during_prompt):
            result = self.dialog._dispatch("plugin_scope", card_id, action, "external")
        self.assertEqual(result["error_code"], "project_changed")
        self.assertEqual(manifest.read_bytes(), saved)
        self.assertEqual(card["project"]["digest"], self.projects.summary(pid)["digest"])
