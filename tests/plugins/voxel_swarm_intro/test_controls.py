# -*- coding: utf-8 -*-
"""三维视图「外观」页的卡片：只有重播入口与参数位置提示。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QWidget

from plugins.voxel_swarm_intro.controls import SETTINGS_HINT, SwarmPanel


class CardTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bandscope.app.qt_bootstrap import configure_qt_plugin_path

        configure_qt_plugin_path()
        cls.app = QApplication.instance() or QApplication([])

    def make_panel(self):
        panel = SwarmPanel()
        self.addCleanup(panel.deleteLater)
        self.replays = []
        panel.replay_requested.connect(lambda: self.replays.append(True))
        return panel


class CardTests(CardTestCase):
    def test_card_only_offers_replay_and_a_pointer_to_the_settings_entry(self):
        panel = self.make_panel()
        self.assertIsInstance(panel, QWidget)
        self.assertEqual(panel.btn_replay.text(), "重播入场效果")
        self.assertEqual(panel.lbl_hint.text(), SETTINGS_HINT)
        self.assertIn("插件管理", panel.lbl_hint.text())
        self.assertIn("设置", panel.lbl_hint.text())

    def test_card_has_no_parameter_controls(self):
        panel = self.make_panel()
        self.assertFalse(hasattr(panel, "switch_enabled"))
        self.assertFalse(hasattr(panel, "_sliders"))
        self.assertFalse(hasattr(panel, "btn_reset"))

    def test_replay_button_emits(self):
        panel = self.make_panel()
        panel.btn_replay.click()
        self.assertEqual(self.replays, [True])


if __name__ == "__main__":
    unittest.main()
