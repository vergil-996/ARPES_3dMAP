"""离屏检查插件卡如何区分可编辑内容、运行中的版本和用户的使用范围选择。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

from PyQt5.QtWidgets import QApplication, QLabel, QPlainTextEdit, QPushButton

from bandscope.builtin.agent.cards import PLUGIN_SCOPE_LABELS, make_card
from bandscope.builtin.agent.auth import AuthorizationManager
from bandscope.builtin.agent.projects import ProjectService


class AuthoringCardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.calls = []
        self.project = {
            "name": "选区能谱", "description": "计算能谱并标注单位",
            "applicability": "有矩形选区的二维图", "changes": "由均值改为积分",
            "risk": "读取选区，新建曲线页，不写文件。", "next_step": "在选区菜单打开。",
            "version": "0.3", "complete": True, "digest": "c" * 64,
            "trial_version": "", "action_scopes": {},
            "selftest": {"details": {"numeric_state": "passed"}},
        }
        self.payload = {
            "kind": "plugin", "card_id": "card1", "project_id": "probe.card",
            "project": self.project, "trial_loaded": False, "status": "open",
        }

    def render(self):
        def dispatch(*args):
            self.calls.append(args)
            return {"ok": False, "error_code": "declined"}

        widget = make_card(self.payload, dispatch)
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.hide)
        widget.show()
        self.app.processEvents()
        return widget

    @staticmethod
    def text(widget):
        return "\n".join(label.text() for label in widget.findChildren(QLabel) if label.isVisible())

    def test_manual_by_default_no_technical_fields_until_expanded(self):
        card = self.render()
        text = self.text(card)
        for part in ("选区能谱", "标注单位", "矩形选区", "由均值改为积分", "不写文件",
                     "在选区菜单打开", "仅手动使用", "主程序", "隔离自测", "结束试用", "恢复上一版"):
            self.assertIn(part, text)
        for part in ("probe.card", self.project["digest"], "下次启动", "当前试用"):
            self.assertNotIn(part, text)
        details = card.findChild(QPlainTextEdit)
        self.assertTrue(details.isHidden())
        toggle = next(b for b in card.findChildren(QPushButton) if b.text() == "技术详情")
        toggle.click()
        self.assertTrue(details.isVisible())
        self.assertTrue(details.isReadOnly())
        for part in ("probe.card", self.project["digest"], "numeric_state"):
            self.assertIn(part, details.toPlainText())
        toggle.click()
        self.assertFalse(details.isVisible())
        self.assertEqual(self.calls, [])
        trial = card.menu_actions["reload"]
        self.assertEqual(trial.text(), "开始试用")
        trial.trigger()
        self.assertEqual(self.calls, [("plugin_action", "card1", "reload")])

    def test_trial_confirmation_shows_risks_and_keeps_raw_arguments_collapsed(self):
        self.payload = {
            "kind": "permission", "card_id": "permission1", "tool": "reload_project",
            "args": {"project_id": "probe.card", "confirmed_content_sha256": self.project["digest"]},
            "target": self.project["name"], "preview": {"text": self.project["risk"]},
            "message": "需要对这次修改重新确认。",
        }
        card = self.render()
        text = self.text(card)
        for part in ("选区能谱", "不写文件", "主程序", "隔离自测", "取消本次试用"):
            self.assertIn(part, text)
        for part in ("probe.card", "reload_project", self.project["digest"]):
            self.assertNotIn(part, text)
        self.assertTrue(card.details_body.isHidden())
        card.deny_button.click()
        self.assertEqual(self.calls, [("decline", "permission1")])

    def test_project_service_risks_scope_and_unavailable_service(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        service = ProjectService(root, authorization=AuthorizationManager("ask"))
        pid = "probe_card"
        key = "probe_card:mean"
        manifest = {
            "manifest_version": 2, "id": pid, "name": "选区均值", "version": "0.3.0",
            "api_version": "2.0", "requires_app": ">=2.3.0,<3.0.0", "entry_point": "entry:Plugin",
            "permissions": ["read_data", "workspace_write", "export"],
            "contributes": {"agent_tools": [key], "ui_slots": ["probe_card:panel"]},
        }
        first = service.write_file(pid, "plugin.json", json.dumps(manifest), "")
        self.assertTrue(first["ok"], first)
        saved = service.write_file(pid, "entry.py", "class Plugin: pass", first["project_digest"])
        self.assertTrue(saved["ok"], saved)
        access = Mock()
        access.describe.return_value = {}
        self.payload.update(project_id=pid, project=service.card_summary(pid, access=access))
        card = self.render()
        text = self.text(card)
        for part in ("选区均值", "界面按钮或面板", "读取科研数据", "可以更改工作区页面",
                     "可以写出文件", "仅手动使用", "尚未运行"):
            self.assertIn(part, text)
        self.assertNotIn(pid, text)
        self.assertIn(key, card.scope_buttons)
        access.describe.side_effect = RuntimeError("offline")
        self.payload["project"] = service.card_summary(pid, access=access)
        card.update_card(self.payload)
        self.app.processEvents()
        self.assertIn("核实当前设置", self.text(card))
        self.assertNotIn("仅手动使用", self.text(card))
        self.assertFalse(card.scope_buttons)

    def test_pending_confirmation_does_not_report_a_failed_activation(self):
        self.payload.update(status="error", last_action="load_project",
                            last_receipt={"ok": False, "error_code": "confirmation_required"})
        card = self.render()
        self.assertIn("未确认试用", self.text(card))
        self.assertNotIn("试用失败", self.text(card))

    def test_failed_trial_keeps_previous_version_separate_from_draft(self):
        self.project.update(trial_version="0.2", trial_digest="b" * 64)
        self.payload.update(
            status="error", last_action="reload_project", installed_version="0.1",
            trial_loaded=True, last_receipt={"ok": False, "restored_previous": True})
        card = self.render()
        text = self.text(card)
        for part in ("编辑版 v0.3", "当前试用 v0.2", "下次启动 v0.1", "试用失败", "已恢复", "尚未生效"):
            self.assertIn(part, text)
        self.assertNotIn("当前试用 v0.3", text)
        self.assertTrue(card.open_button.isEnabled())
        self.assertEqual(card.menu_actions["reload"].text(), "重新试用")
        self.payload.update(trial_loaded=False, last_receipt={"ok": False})
        card.update_card(self.payload)
        self.app.processEvents()
        self.assertFalse(card.open_button.isEnabled())
        self.assertNotIn("已恢复", self.text(card))
        self.assertNotIn("当前试用", self.text(card))

    def test_same_version_different_content_invalidates_previous_result(self):
        self.project.update(trial_version="0.3", trial_digest="b" * 64,
                            test={"state": "passed", "content_sha256": "b" * 64})
        self.payload.update(trial_loaded=True)
        card = self.render()
        self.assertIn("尚未生效", self.text(card))
        self.assertIn("重新测试", card.test_label.text())
        self.assertNotIn("测试通过", card.test_label.text())

    def test_scope_choices_are_local_requests_no_optimistic_grant(self):
        self.project["action_scopes"] = {
            "a": {"title": "积分", "scope": "manual", "active": True, "editable": True},
            "b": {"title": "保存", "scope": "internal", "active": True,
                  "legacy": True, "editable": False},
            "c": {"title": "统计", "selected": "internal", "active": False, "editable": True},
        }
        card = self.render()
        before = self.text(card)
        self.assertIn("积分 · 仅手动使用", before)
        self.assertIn("保存 · 内置助手也能用（沿用旧版设置）", before)
        self.assertIn("统计 · 尚未运行", before)
        self.assertEqual(set(card.scope_buttons), {"a", "c"})
        for key, button in card.scope_buttons.items():
            actions = button.menu().actions()
            self.assertEqual([a.text() for a in actions], list(PLUGIN_SCOPE_LABELS.values()))
            for action in actions:
                action.trigger()
                self.assertEqual(self.calls[-1], ("plugin_scope", "card1", key, action.data()))
                self.assertEqual(self.text(card), before)
        self.assertEqual(len(self.calls), 6)
        card.set_model_outputting(True)
        self.assertFalse(button.isEnabled())
        action.trigger()
        self.assertEqual(len(self.calls), 6)
        card.set_model_outputting(False)
        self.assertTrue(button.isEnabled())

    def test_pending_wider_choice_is_not_current_and_stale_menu_cannot_dispatch(self):
        self.project["action_scopes"] = {
            "a": {"title": "积分", "scope": "manual", "selected": "external",
                  "pending": True, "active": True, "editable": True},
        }
        card = self.render()
        text = self.text(card)
        self.assertIn("积分 · 仅手动使用", text)
        self.assertIn("待重新试用", text)
        self.assertIn("外部助手也能用，尚未生效", text)
        old = card.scope_buttons["a"].menu().actions()[-1]
        self.project["action_scopes"]["a"].update(scope="external", pending=False)
        card.update_card(self.payload)
        old.trigger()
        self.assertEqual(self.calls, [])
        self.app.processEvents()
        self.assertIn("积分 · 内置助手和已连接的外部助手也能用", self.text(card))
        self.assertNotIn("尚未生效", self.text(card))
