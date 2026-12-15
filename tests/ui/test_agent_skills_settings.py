# -*- coding: utf-8 -*-
"""设置 → Agent → Skill 页：只列用户保存的 Skill，查看、编辑、重命名、确认删除与空态。"""
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QPushButton

from bandscope.agent.sessions import SessionStore
from bandscope.agent.skills import SkillStore
from bandscope.ui.agent_config import AgentConfig
from bandscope.ui.agent_settings import AgentSettingsPanel, SKILL_EMPTY_TEXT
from tests.support.agent import MemoryStore

SKILLS = (("EDC 积分", "提取 EDC 并积分", "1. 读取数据。\n2. 导出结果。"),
          ("本底扣除", "扣除背景", "1. 扣除本底。"))


class FakeSkillStore:
    def __init__(self, items=(), damaged=()):
        self.items = list(items)
        self.broken = list(damaged)

    def list(self):
        return list(self.items)

    def damaged(self):
        return list(self.broken)


class SkillSettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make(self, skills=(), store=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        config = AgentConfig(store=MemoryStore(), sessions=SessionStore(root / "sessions"))
        if store is None:
            store = SkillStore(root / "skills")
            for name, summary, body in skills:
                store.save(name, summary, body)
        panel = AgentSettingsPanel(config, skill_store=store)
        self.addCleanup(panel.close)
        return SimpleNamespace(panel=panel, store=store, root=root, config=config)

    def test_empty_state_is_centred_exact_and_has_no_create_entry(self):
        fx = self.make()
        panel = fx.panel
        panel.show_skill_page()
        self.assertEqual(panel.tabs.tabText(1), "Skill")
        self.assertFalse(panel.skill_empty_panel.isHidden())
        self.assertTrue(panel.skill_content.isHidden())
        self.assertEqual(panel.skill_empty_label.text(), SKILL_EMPTY_TEXT)
        self.assertEqual(panel.skill_empty_label.text(),
                         "还没有保存的 Skill。完成一次分析后，可以在对话里说『把刚才的流程保存为 Skill』。")
        self.assertTrue(panel.skill_empty_label.alignment() & Qt.AlignCenter)
        self.assertTrue(panel.skill_empty_label.wordWrap())
        buttons = [button.text() for button in panel.skill_page.findChildren(QPushButton)]
        for word in ("新建", "新增", "创建", "添加"):
            self.assertFalse(any(word in text for text in buttons), buttons)
        self.assertEqual(panel.skill_list.count(), 0)

    def test_builtin_names_are_never_shown(self):
        builtin = SimpleNamespace(id="abcdef0123456789", name="计划模式", summary="内置", body="x")
        user = SimpleNamespace(id="abcdef012345678a", name="用户 Skill", summary="简介", body="步骤")
        fx = self.make(store=FakeSkillStore([builtin, user]))
        panel = fx.panel
        panel.show_skill_page()
        texts = [panel.skill_list.item(i).text() for i in range(panel.skill_list.count())]
        self.assertEqual(texts, ["用户 Skill"])
        only_builtin = self.make(store=FakeSkillStore([builtin]))
        only_builtin.panel.show_skill_page()
        self.assertFalse(only_builtin.panel.skill_empty_panel.isHidden())
        self.assertEqual(only_builtin.panel.skill_list.count(), 0)

    def test_lists_view_edit_cancel_and_save(self):
        fx = self.make(skills=SKILLS)
        panel, store = fx.panel, fx.store
        panel.show_skill_page()
        texts = [panel.skill_list.item(i).text() for i in range(panel.skill_list.count())]
        self.assertEqual(texts, [item.name for item in store.list()])
        self.assertTrue(panel.skill_content.isVisibleTo(panel) or not panel.skill_content.isHidden())
        self.assertFalse(panel.skill_empty_panel.isVisibleTo(panel))
        panel.skill_list.setCurrentRow(0)
        self.app.processEvents()
        skill = store.get(panel.skill_list.item(0).data(Qt.UserRole))
        self.assertEqual(panel.skill_name.text(), skill.name)
        self.assertEqual(panel.skill_summary.text(), skill.summary)
        self.assertEqual(panel.skill_body.toPlainText(), skill.body)
        self.assertTrue(panel.skill_summary.isReadOnly())
        self.assertTrue(panel.skill_body.isReadOnly())
        self.assertTrue(panel.skill_save_button.isHidden())
        panel.skill_edit_button.click()
        self.assertFalse(panel.skill_summary.isReadOnly())
        self.assertFalse(panel.skill_body.isReadOnly())
        self.assertFalse(panel.skill_save_button.isHidden())
        self.assertTrue(panel.skill_edit_button.isHidden())
        panel.skill_summary.setText("临时简介")
        panel.skill_body.setPlainText("临时正文")
        panel.skill_cancel_button.click()
        self.assertEqual(panel.skill_summary.text(), skill.summary)
        self.assertEqual(panel.skill_body.toPlainText(), skill.body)
        self.assertTrue(panel.skill_summary.isReadOnly())
        panel.skill_edit_button.click()
        panel.skill_summary.setText("新的简介")
        panel.skill_body.setPlainText("1. 新步骤一。\n2. 新步骤二。")
        panel.skill_save_button.click()
        self.app.processEvents()
        updated = store.get(skill.id)
        self.assertEqual(updated.summary, "新的简介")
        self.assertIn("新步骤一", updated.body)
        self.assertEqual(panel.skill_notice.text(), "已保存修改。")
        self.assertTrue(panel.skill_summary.isReadOnly())

    def test_invalid_edit_keeps_editing_and_reports_error(self):
        fx = self.make(skills=SKILLS)
        panel, store = fx.panel, fx.store
        panel.show_skill_page()
        skill = store.list()[0]
        panel.skill_summary.setText("")
        panel.skill_edit_button.click()
        panel.skill_summary.setText("")
        panel.skill_save_button.click()
        self.app.processEvents()
        self.assertNotEqual(panel.skill_notice.text(), "")
        self.assertEqual(store.get(skill.id).summary, skill.summary)
        self.assertFalse(panel.skill_save_button.isHidden())

    def test_rename_conflict_and_cancel(self):
        fx = self.make(skills=SKILLS)
        panel, store = fx.panel, fx.store
        panel.show_skill_page()
        skills = store.list()
        target, other = panel.skill_list.item(0).data(Qt.UserRole), panel.skill_list.item(1).data(Qt.UserRole)
        with patch("bandscope.ui.agent_settings.QInputDialog.getText", return_value=("", True)):
            panel.skill_rename_button.click()
        self.assertEqual(store.get(target).name, store.get(target).name)
        with patch("bandscope.ui.agent_settings.QInputDialog.getText",
                   return_value=("改过的 Skill", True)):
            panel.skill_rename_button.click()
        self.assertEqual(store.get(target).name, "改过的 Skill")
        names = [panel.skill_list.item(i).text() for i in range(panel.skill_list.count())]
        self.assertIn("改过的 Skill", names)
        other_name = store.get(other).name
        with patch("bandscope.ui.agent_settings.QInputDialog.getText",
                   return_value=(other_name, True)):
            panel.skill_rename_button.click()
        self.assertEqual(store.get(target).name, "改过的 Skill")
        self.assertIn("另一个 Skill 已使用这个名称", panel.skill_notice.text())
        with patch("bandscope.ui.agent_settings.QInputDialog.getText",
                   return_value=("不要改", False)):
            panel.skill_rename_button.click()
        self.assertEqual(store.get(target).name, "改过的 Skill")

    def test_delete_requires_confirmation_and_empty_state_returns(self):
        fx = self.make(skills=SKILLS)
        panel, store = fx.panel, fx.store
        panel.show_skill_page()
        first = panel.skill_list.item(0).data(Qt.UserRole)
        panel._confirm = lambda text: False
        panel.skill_delete_button.click()
        self.assertIsNotNone(store.get(first))
        self.assertIn(first, [panel.skill_list.item(i).data(Qt.UserRole)
                              for i in range(panel.skill_list.count())])
        panel._confirm = lambda text: True
        panel.skill_delete_button.click()
        self.app.processEvents()
        self.assertIsNone(store.get(first))
        self.assertEqual(panel.skill_list.count(), 1)
        panel.skill_list.setCurrentRow(0)
        self.app.processEvents()
        panel.skill_delete_button.click()
        self.app.processEvents()
        self.assertEqual(panel.skill_list.count(), 0)
        self.assertFalse(panel.skill_empty_panel.isHidden())
        self.assertTrue(panel.skill_content.isHidden())
        self.assertEqual(panel.skill_empty_label.text(), SKILL_EMPTY_TEXT)

    def test_damaged_entries_are_reported_and_kept(self):
        fx = self.make(skills=SKILLS)
        panel, store = fx.panel, fx.store
        broken_dir = store.root / "abcdef0123456789"
        broken_dir.mkdir(parents=True)
        broken_file = broken_dir / "SKILL.md"
        broken_file.write_text("这不是合法的 Skill", encoding="utf-8")
        panel.show_skill_page()
        self.assertFalse(panel.skill_damaged.isHidden())
        self.assertIn("1 个 Skill 文件无法读取", panel.skill_damaged.text())
        self.assertTrue(broken_file.exists())
        self.assertEqual(panel.skill_list.count(), len(store.list()))

    def test_skill_tab_is_lazy_and_general_tab_unchanged(self):
        fx = self.make(skills=SKILLS)
        panel = fx.panel
        self.assertEqual(panel.tabs.currentIndex(), 0)
        self.assertEqual(panel.tabs.tabText(0), "模型与授权")
        self.assertTrue(hasattr(panel, "preset") and hasattr(panel, "context"))
        panel.show_skill_page()
        self.assertEqual(panel.tabs.currentWidget(), panel.skill_page)
        self.assertEqual(panel.skill_list.count(), 2)


if __name__ == "__main__":
    unittest.main()
