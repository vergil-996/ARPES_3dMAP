# -*- coding: utf-8 -*-
"""顶部栏 Agent 按钮、状态标记与主窗口关闭：浮标在真实主窗口上的接入。"""
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5 import sip
from PyQt5.QtCore import Qt
from PyQt5.QtWidgets import QApplication, QDialog

from bandscope.agent.credentials import Provider, ProviderStore
from bandscope.agent.deepseek import ENDPOINT, MODEL
from bandscope.ui.agent_pet import WORKING, AgentStateMark
from tests.support.agent import MemoryStore, isolated_agent
from tests.support.view_recipe import control_window


class _Turn:
    """只带累计量的回合替身：让状态判定落到「工作中」；关闭时 _finish() 还会读 report()。"""

    messages = []
    tokens = 0
    used = 0
    last_call_id = ""

    def report(self):
        return {"model": MODEL, "endpoint_host": "api.deepseek.com", "effort": "max",
                "instruction": "测试提示", "prompt_fingerprint": "0" * 16, "tool_fingerprint": "1" * 16,
                "tools": [], "context_window": 1_000_000, "steps_limit": 0, "budget": 0,
                "requests": [], "compactions": [], "recovery_rounds": 0, "tokens": 0, "context_tokens": 0}


class TopBarEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        window = control_window()

        def close_window():
            # control_window() 的 close 会连同窗口一起销毁；已经销毁时不再重复调用。
            if not sip.isdeleted(window):
                window.close()

        self.addCleanup(close_window)
        window.setAttribute(Qt.WA_DontShowOnScreen)
        window.resize(1280, 800)
        window.show()
        window.settings.remove("agent")
        self.addCleanup(window.settings.remove, "agent")
        store = MemoryStore()
        store.save(Provider(ProviderStore.new_id(), "DeepSeek", ENDPOINT, MODEL, "test-only"))
        isolated_agent(window, tmp.name, store=store)
        models = patch("bandscope.ui.agent_dialog.list_models", lambda key, endpoint, timeout=30: [MODEL])
        models.start()
        self.addCleanup(models.stop)
        self.window = window
        self.app.processEvents()

    def _open(self):
        self.window.open_agent()
        dialog = self.window.agent_dialog
        dialog.pet._app_active = lambda: True  # 离屏环境里应用拿不到激活状态
        return dialog

    def test_top_bar_button_opens_the_window_from_pet_and_hidden(self):
        dialog = self._open()
        self.assertIsNotNone(self.window.btn_agent.findChild(AgentStateMark))
        dialog.showMinimized()
        self.app.processEvents()
        self.app.processEvents()
        self.assertEqual(dialog.surface, "pet")
        self.assertTrue(dialog.pet.isVisible())
        self.window.btn_agent.click()
        self.assertEqual(dialog.surface, "window")
        self.assertTrue(dialog.isVisible())
        self.assertFalse(dialog.pet.isVisible())

        dialog.collapse()
        dialog.hide_pet()
        self.assertEqual(dialog.surface, "hidden")
        self.assertFalse(dialog.pet.isVisible())
        self.window.btn_agent.click()
        self.assertEqual(dialog.surface, "window")
        self.assertTrue(dialog.isVisible())

    def test_mark_shows_only_when_the_pet_is_hidden_and_busy(self):
        dialog = self._open()
        mark = self.window.btn_agent.findChild(AgentStateMark)
        self.assertFalse(mark.isVisible())
        dialog.hide_pet()
        self.assertFalse(mark.isVisible())
        dialog.turn = _Turn()
        dialog._emit_activity()
        self.assertTrue(mark.isVisible())
        self.assertEqual(mark._state, WORKING)
        dialog._surface = "pet"
        dialog._emit_activity()
        self.assertFalse(mark.isVisible())

    def test_closing_the_main_window_tears_down_the_pet(self):
        dialog = self._open()
        dialog.collapse()
        self.assertTrue(dialog.pet.isVisible())
        # 主窗口关闭会销毁整个窗口树：收尾结果在 finished 发出时读取。
        seen = []
        dialog.finished.connect(lambda code: seen.append((code, dialog.surface, dialog.pet.isVisible())))
        self.window.close()
        self.assertEqual(seen, [(QDialog.Rejected, "window", False)])


if __name__ == "__main__":
    unittest.main()
