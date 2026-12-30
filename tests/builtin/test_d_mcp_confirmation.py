"""两处启桥操作必须分别征得连接和每次发送图像的同意。"""
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from PyQt5 import QtCore, QtWidgets

from bandscope.builtin.agent.dialog import AgentDialog
from bandscope.builtin.agent.settings import AgentSettingsPage


class McpConfirmationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])

    def _enable(self, entry, runtime):
        # 保留真实的启桥方法和提示框，仅替代无关的会话、网络与凭据界面。
        surface = SimpleNamespace(
            runtime=runtime, refresh_mcp_status=lambda: None,
            mcp_target_label=QtWidgets.QLabel(), mcp_status=QtWidgets.QLabel(),
        )
        entry(surface)

    def test_both_ui_entries_ask_before_pairing_and_each_image(self):
        for entry in (AgentDialog._enable_mcp, AgentSettingsPage._mcp_enable):
            with self.subTest(entry=entry.__qualname__):
                runtime = SimpleNamespace()
                prompts = []
                box = QtWidgets.QMessageBox
                answers = iter((box.No, box.Yes, box.No, box.Yes, box.Cancel))

                def respond(widget):
                    self.assertEqual(widget.textFormat(), QtCore.Qt.PlainText)
                    self.assertEqual(widget.standardButton(widget.defaultButton()), box.No)
                    prompts.append((widget.windowTitle(), widget.text()))
                    return next(answers)

                def start():
                    self.assertFalse(runtime.confirm_mcp_pair("<b>客户端 A</b>"))
                    self.assertTrue(runtime.confirm_mcp_pair("客户端 B"))
                    return {"ok": True, "target": "isolated"}

                runtime.start_mcp = start
                with patch.object(box, "exec_", respond):
                    self._enable(entry, runtime)
                    self.assertFalse(runtime.confirm_mcp_image("发送图像一"))
                    self.assertTrue(runtime.confirm_mcp_image("发送图像二"))
                    self.assertFalse(runtime.confirm_mcp_pair("客户端 C"))
                    self.assertFalse(runtime.confirm_mcp_image(""))
                self.assertNotEqual(prompts[0][0], prompts[2][0])
                self.assertEqual(
                    [text for _, text in prompts],
                    ["<b>客户端 A</b>", "客户端 B", "发送图像一", "发送图像二", "客户端 C"],
                )

    def test_start_failure_restores_previous_callbacks(self):
        for entry in (AgentDialog._enable_mcp, AgentSettingsPage._mcp_enable):
            with self.subTest(entry=entry.__qualname__):
                old_pair = lambda _: False
                runtime = SimpleNamespace(
                    confirm_mcp_pair=old_pair, confirm_mcp_image=None,
                    start_mcp=lambda: {"ok": False, "message": "桥接不可用"},
                )
                self._enable(entry, runtime)
                self.assertIs(runtime.confirm_mcp_pair, old_pair)
                self.assertIsNone(runtime.confirm_mcp_image)
