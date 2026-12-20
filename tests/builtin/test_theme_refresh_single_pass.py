# -*- coding: utf-8 -*-
"""G1-014：一次主题点击只触发一次整窗控件重刷与一次工作区 apply_theme。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtGui import QPalette

import bandscope.ui.theme as theme
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_SHELL_THEME_CHANGED,
)
from bandscope.ui.day_night_switch import DayNightSwitch
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
)


class ThemeRefreshSinglePassTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        theme.set_theme("light")
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-theme-single-pass-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        theme.set_theme("light")
        self._tmp.cleanup()

    def boot(self):
        runtime, receipt = boot_wave2_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        self.window = self.shell._ensure_window_raw()
        self.window.resize(1280, 800)
        self.window.show()
        process_events(self.app)
        self.assertEqual(self.shell.current_theme(), "light")
        switches = self.window.findChildren(DayNightSwitch)
        self.assertTrue(switches)
        self.switch = switches[0]
        self.panel = self.workspace._left_panel
        self.grid = self.workspace._view_grid
        self.assertIsNotNone(self.panel)
        self.assertIsNotNone(self.grid)
        return runtime

    def test_one_click_runs_exactly_one_widget_theme_pass(self):
        self.boot()
        events = []
        runtime = self.runtime
        subscription = runtime.events.subscribe(
            EVENT_SHELL_THEME_CHANGED, lambda payload: events.append(dict(payload))
        )
        try:
            with mock.patch.object(
                theme, "apply_widget_theme", wraps=theme.apply_widget_theme
            ) as apply_spy, mock.patch.object(
                self.window, "apply_theme", wraps=self.window.apply_theme
            ) as window_theme, mock.patch.object(
                self.panel, "apply_theme", wraps=self.panel.apply_theme
            ) as panel_theme, mock.patch.object(
                self.grid, "apply_theme", wraps=self.grid.apply_theme
            ) as grid_theme, mock.patch.object(
                self.canvas, "refresh_view", wraps=self.canvas.refresh_view
            ) as refresh_spy:
                self.switch.click()
                animation = self.switch._theme_animation
                self.assertEqual(animation.state(), animation.Running)
                animation.setCurrentTime(280)
                self.assertAlmostEqual(self.switch.progress, 0.5)
                animation.setCurrentTime(560)
                self.assertEqual(self.switch.progress, 1.0)
                process_events(self.app)

                self.assertEqual(theme.current_theme(), "dark")
                self.assertEqual(self.shell.current_theme(), "dark")
                self.assertEqual(self.switch.theme_name(), "dark")
                self.assertEqual(events[-1]["theme"], "dark")
                self.assertTrue(events[-1].get("widgets_refreshed"))
                roots = [id(call.args[0]) for call in apply_spy.call_args_list]
                self.assertEqual(roots.count(id(self.window)), 1)
                self.assertEqual(len(roots), len(set(roots)))
                self.assertEqual(window_theme.call_count, 1)
                self.assertEqual(panel_theme.call_count, 1)
                self.assertEqual(grid_theme.call_count, 1)
                refresh_spy.assert_not_called()
                self.assertIn("palette(window)", self.window.styleSheet())
                self.assertEqual(
                    self.window.palette().color(QPalette.Window).name().upper(),
                    theme.BG_0,
                )

                # 再次点击（dark -> light）：仍然各一次。
                apply_spy.reset_mock()
                window_theme.reset_mock()
                panel_theme.reset_mock()
                grid_theme.reset_mock()
                self.switch.click()
                animation = self.switch._theme_animation
                self.assertEqual(animation.state(), animation.Running)
                animation.setCurrentTime(280)
                self.assertAlmostEqual(self.switch.progress, 0.5)
                animation.setCurrentTime(560)
                self.assertEqual(self.switch.progress, 0.0)
                process_events(self.app)
                self.assertEqual(theme.current_theme(), "light")
                self.assertEqual(self.shell.current_theme(), "light")
                self.assertEqual(events[-1]["theme"], "light")
                roots = [id(call.args[0]) for call in apply_spy.call_args_list]
                self.assertEqual(roots.count(id(self.window)), 1)
                self.assertEqual(len(roots), len(set(roots)))
                self.assertEqual(window_theme.call_count, 1)
                self.assertEqual(panel_theme.call_count, 1)
                self.assertEqual(grid_theme.call_count, 1)
                refresh_spy.assert_not_called()

                # 重复设置当前主题：完全空操作，不再触发整窗遍历。
                apply_spy.reset_mock()
                window_theme.reset_mock()
                panel_theme.reset_mock()
                grid_theme.reset_mock()
                self.shell.set_theme("light")
                process_events(self.app)
                apply_spy.assert_not_called()
                self.assertEqual(window_theme.call_count, 0)
                self.assertEqual(panel_theme.call_count, 0)
                self.assertEqual(grid_theme.call_count, 0)
                self.assertEqual(len(events), 2)
        finally:
            subscription.release()


if __name__ == "__main__":  # pragma: no cover
    unittest.main()
