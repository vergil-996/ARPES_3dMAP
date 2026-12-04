# -*- coding: utf-8 -*-
"""参数面板：滑块与开关联动、恢复默认、外部状态刷新与重播信号。

槽函数由用户交互触发，任何异常都会让整个应用崩溃，所以逐个覆盖。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from plugins.voxel_swarm_intro.controls import SwarmPanel
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_DURATION,
    DEFAULT_MAGNET,
    DEFAULT_POINTS,
    DEFAULT_SIZE,
    DEFAULT_SPREAD,
    DEFAULT_SWIRL,
    SwarmParams,
)


class PanelTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bandscope.app.qt_bootstrap import configure_qt_plugin_path

        configure_qt_plugin_path()
        cls.app = QApplication.instance() or QApplication([])

    def make_panel(self, params=None):
        params = params if params is not None else SwarmParams()
        panel = SwarmPanel(params)
        self.addCleanup(panel.deleteLater)
        self.changes = []
        self.replays = []
        panel.changed.connect(lambda: self.changes.append(True))
        panel.replay_requested.connect(lambda: self.replays.append(True))
        return panel


class InitialStateTests(PanelTestCase):
    def test_controls_reflect_the_parameters(self):
        panel = self.make_panel(SwarmParams(points=30000, duration=3.0, magnet=3.5))
        self.assertTrue(panel.switch_enabled.isChecked())
        self.assertEqual(panel._sliders["points"][0].value(), 30)
        self.assertEqual(panel._sliders["points"][1].text(), "30,000")
        self.assertEqual(panel._sliders["duration"][1].text(), "3.0")
        self.assertEqual(panel._sliders["magnet"][1].text(), "3.5")
        self.assertEqual(self.changes, [])

    def test_switch_off_shows_the_disabled_hint(self):
        panel = self.make_panel(SwarmParams(enabled=False))
        self.assertFalse(panel.switch_enabled.isChecked())
        self.assertIn("已关闭", panel.lbl_message.text())


class InteractionTests(PanelTestCase):
    def test_slider_updates_the_parameter_and_emits(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        panel._sliders["points"][0].setValue(42)
        self.assertEqual(params.points, 42000)
        self.assertEqual(panel._sliders["points"][1].text(), "42,000")
        self.assertEqual(len(self.changes), 1)

    def test_every_slider_writes_its_own_parameter(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        panel._sliders["duration"][0].setValue(35)
        panel._sliders["magnet"][0].setValue(30)
        panel._sliders["swirl"][0].setValue(12)
        panel._sliders["spread"][0].setValue(25)
        panel._sliders["size"][0].setValue(18)
        self.assertAlmostEqual(params.duration, 3.5)
        self.assertAlmostEqual(params.magnet, 3.0)
        self.assertAlmostEqual(params.swirl, 1.2)
        self.assertAlmostEqual(params.spread, 2.5)
        self.assertAlmostEqual(params.size, 1.8)
        self.assertEqual(len(self.changes), 5)

    def test_switch_updates_the_parameter(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        panel.switch_enabled.setChecked(False)
        self.assertFalse(params.enabled)
        self.assertIn("已关闭", panel.lbl_message.text())
        self.assertEqual(len(self.changes), 1)

    def test_reset_restores_defaults_and_emits_once(self):
        params = SwarmParams(points=50000, duration=5.0, magnet=1.0, swirl=1.5, spread=3.0, size=2.0)
        panel = self.make_panel(params)
        panel._on_reset()
        self.assertEqual(params.points, DEFAULT_POINTS)
        self.assertAlmostEqual(params.duration, DEFAULT_DURATION)
        self.assertAlmostEqual(params.magnet, DEFAULT_MAGNET)
        self.assertAlmostEqual(params.swirl, DEFAULT_SWIRL)
        self.assertAlmostEqual(params.spread, DEFAULT_SPREAD)
        self.assertAlmostEqual(params.size, DEFAULT_SIZE)
        self.assertEqual(panel._sliders["points"][1].text(), "60,000")
        self.assertEqual(len(self.changes), 1)

    def test_replay_button_emits_without_touching_parameters(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        panel.btn_replay.click()
        self.assertEqual(self.replays, [True])
        self.assertEqual(self.changes, [])


class RefreshTests(PanelTestCase):
    def test_external_state_is_synced_without_emitting(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        params.points = 5000
        params.enabled = False
        params.duration = 4.0
        panel.refresh_from_state()
        self.assertEqual(panel._sliders["points"][0].value(), 5)
        self.assertEqual(panel._sliders["duration"][1].text(), "4.0")
        self.assertFalse(panel.switch_enabled.isChecked())
        self.assertEqual(self.changes, [])

    def test_out_of_range_state_is_clamped_into_the_slider_range(self):
        params = SwarmParams(points=10 ** 7, duration=99.0)
        panel = self.make_panel(params)
        self.assertEqual(panel._sliders["points"][0].value(), 200)
        self.assertEqual(panel._sliders["points"][1].text(), "200,000")
        self.assertEqual(panel._sliders["duration"][0].value(), 60)

    def test_unknown_slider_name_is_ignored(self):
        panel = self.make_panel()
        panel._on_slider_changed("does_not_exist")
        self.assertEqual(self.changes, [])


if __name__ == "__main__":
    unittest.main()
