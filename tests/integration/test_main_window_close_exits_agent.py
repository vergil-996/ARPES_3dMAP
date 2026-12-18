# -*- coding: utf-8 -*-
"""关闭主窗口时自动关闭 Agent 窗口与附属窗并退出事件循环的集成回归。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5 import QtCore, QtWidgets

from bandscope.kernel import bootstrap
from bandscope.kernel.bootstrap import EVENT_SHELL_WINDOW_CLOSING
from bandscope.kernel.lifecycle import KernelRuntime


class MainWindowCloseExitsAgentTests(unittest.TestCase):
    def setUp(self) -> None:
        self.app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
        self._tmp = tempfile.TemporaryDirectory()
        self.kernel = KernelRuntime(data_root=Path(self._tmp.name) / "data")
        receipt = self.kernel.boot()
        self.assertTrue(receipt.ok, msg=f"内核启动失败：{receipt}")

    def tearDown(self) -> None:
        try:
            self.kernel.shutdown()
        finally:
            self._tmp.cleanup()
        try:
            QtCore.QCoreApplication.sendPostedEvents(None, QtCore.QEvent.DeferredDelete)
            self.app.processEvents()
        except Exception:
            pass

    def test_closing_main_window_closes_agent_panel_export_settings_and_quits_app(self) -> None:
        shell_service = self.kernel.services.lookup("core.shell")
        agent_service = self.kernel.services.lookup("core.agent")
        self.assertIsNotNone(shell_service)
        self.assertIsNotNone(agent_service)
        agent_runtime = agent_service.runtime
        self.assertIsNotNone(agent_runtime)

        main_window = shell_service._ensure_window_raw()
        main_window.show()
        settings_dialog = shell_service._open_settings_dialog()
        agent_panel = agent_runtime.open_panel()
        self.assertIsNotNone(agent_panel)
        export_dialog = agent_panel.open_export_dialog()
        self.app.processEvents()

        self.assertTrue(main_window.isVisible())
        self.assertTrue(settings_dialog.isVisible())
        self.assertTrue(agent_panel.isVisible())
        self.assertTrue(export_dialog.isVisible())

        closing_events = []
        event_sub = self.kernel.events.subscribe(
            EVENT_SHELL_WINDOW_CLOSING,
            lambda payload=None: closing_events.append(payload),
            owner_plugin_id="test",
        )
        exit_sub = bootstrap._bind_main_window_exit(self.app, self.kernel)

        timed_out = False

        def _on_timeout() -> None:
            nonlocal timed_out
            timed_out = True
            self.app.quit()

        guard = QtCore.QTimer()
        guard.setSingleShot(True)
        guard.timeout.connect(_on_timeout)
        guard.start(5000)

        try:
            QtCore.QTimer.singleShot(0, main_window.close)
            rc = self.app.exec_()
            self.app.processEvents()
        finally:
            guard.stop()
            if exit_sub is not None:
                exit_sub.release()
            event_sub.release()

        self.assertFalse(timed_out, "关闭主窗口后程序未能退出 Qt 事件循环")
        self.assertEqual(rc, 0)
        self.assertEqual(len(closing_events), 1)
        self.assertFalse(main_window.isVisible())
        self.assertFalse(settings_dialog.isVisible())
        self.assertFalse(agent_panel.isVisible())
        self.assertFalse(export_dialog.isVisible())
        self.assertIsNone(agent_runtime._panel)

        # 后续 kernel.shutdown() 再次关闭外壳不应重复广播主窗口关闭事件。
        after_events = []
        after_sub = self.kernel.events.subscribe(
            EVENT_SHELL_WINDOW_CLOSING,
            lambda payload=None: after_events.append(payload),
            owner_plugin_id="test",
        )
        try:
            self.kernel.shutdown()
        finally:
            after_sub.release()
        self.assertEqual(after_events, [])


if __name__ == "__main__":
    unittest.main()
