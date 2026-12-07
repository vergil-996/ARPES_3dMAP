# -*- coding: utf-8 -*-
"""插件管理「设置」入口里的参数面板：滑块与开关联动、恢复默认、外部状态刷新。

槽函数由用户交互触发，任何异常都会让整个应用崩溃，所以逐个覆盖。
"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication, QGridLayout

from plugins.voxel_swarm_intro.settings_panel import (
    GRID_COLUMNS,
    NOTE_TEXT,
    SLIDER_MIN_WIDTH,
    WIDTH_HEADROOM,
    SwarmSettingsPanel,
)
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_DURATION,
    DEFAULT_EXIT_DURATION,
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
        panel = SwarmSettingsPanel(params)
        self.addCleanup(panel.deleteLater)
        self.changes = []
        panel.changed.connect(lambda: self.changes.append(True))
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

    def test_note_explains_when_changes_take_effect(self):
        panel = self.make_panel()
        self.assertEqual(panel.lbl_note.text(), NOTE_TEXT)
        self.assertIn("保存为新建默认值", panel.lbl_note.text())
        self.assertIn("丢弃", panel.lbl_note.text())

    def test_sliders_are_wide_enough_for_the_dialog(self):
        panel = self.make_panel()
        for slider, _value, _spec in panel._sliders.values():
            self.assertGreaterEqual(slider.minimumWidth(), SLIDER_MIN_WIDTH)

    def test_size_hint_leaves_room_for_the_dialog_scrollbar(self):
        # 宿主按 sizeHint 定宽再扣掉纵向滚动条；不留余量时右侧数值会被裁掉。
        panel = self.make_panel()
        self.assertGreaterEqual(
            panel.sizeHint().width(),
            panel.minimumSizeHint().width() + WIDTH_HEADROOM,
        )

    def test_sliders_sit_in_two_columns(self):
        panel = self.make_panel()
        grid = panel.layout().itemAt(1)
        self.assertIsInstance(grid, QGridLayout)
        self.assertEqual(grid.columnCount(), GRID_COLUMNS)
        self.assertEqual(grid.count(), len(panel._sliders))

    def test_switch_keeps_its_natural_size(self):
        # 开关自绘：固定高度小于控件的最小尺寸提示时会被顶回去，渲染成一个圆。
        panel = self.make_panel()
        switch = panel.switch_enabled
        self.assertEqual(switch.size(), switch.sizeHint())
        self.assertGreater(switch.width(), switch.height())

    def test_panel_does_not_duplicate_the_replay_entry(self):
        panel = self.make_panel()
        self.assertFalse(hasattr(panel, "btn_replay"))

    def test_minimum_width_fits_the_host_scroll_area(self):
        # 宿主把面板放进 QScrollArea，滚动区的宽度提示被 Qt 截到 36 倍字体高度；
        # 面板最小宽度超出它（再扣掉纵向滚动条）时右侧数值会被裁掉。
        panel = self.make_panel()
        cap = 36 * panel.fontMetrics().height()
        self.assertLessEqual(panel.minimumSizeHint().width() + 24, cap)


class ExitControlTests(PanelTestCase):
    def test_exit_controls_reflect_the_parameters(self):
        panel = self.make_panel(SwarmParams(exit_enabled=False, exit_duration=1.2))
        self.assertFalse(panel.switch_exit.isChecked())
        self.assertEqual(panel._sliders["exit_duration"][1].text(), "1.2")
        self.assertEqual(self.changes, [])

    def test_exit_switch_updates_the_parameter(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        self.assertIn("散出视野外", panel.lbl_message.text())
        panel.switch_exit.setChecked(False)
        self.assertFalse(params.exit_enabled)
        self.assertNotIn("散出视野外", panel.lbl_message.text())
        self.assertEqual(len(self.changes), 1)

    def test_exit_slider_writes_its_parameter(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        panel._sliders["exit_duration"][0].setValue(12)
        self.assertAlmostEqual(params.exit_duration, 1.2)
        self.assertEqual(len(self.changes), 1)

    def test_external_state_syncs_the_exit_switch_without_emitting(self):
        params = SwarmParams()
        panel = self.make_panel(params)
        params.exit_enabled = False
        params.exit_duration = 0.9
        panel.refresh_from_state()
        self.assertFalse(panel.switch_exit.isChecked())
        self.assertEqual(panel._sliders["exit_duration"][1].text(), "0.9")
        self.assertEqual(self.changes, [])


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
        params = SwarmParams(
            points=50000, duration=5.0, magnet=1.0, swirl=1.5, spread=3.0, size=2.0,
            exit_enabled=False, exit_duration=1.4,
        )
        panel = self.make_panel(params)
        panel.btn_reset.click()
        self.assertEqual(params.points, DEFAULT_POINTS)
        self.assertAlmostEqual(params.duration, DEFAULT_DURATION)
        self.assertAlmostEqual(params.magnet, DEFAULT_MAGNET)
        self.assertAlmostEqual(params.swirl, DEFAULT_SWIRL)
        self.assertAlmostEqual(params.spread, DEFAULT_SPREAD)
        self.assertAlmostEqual(params.size, DEFAULT_SIZE)
        self.assertTrue(params.exit_enabled)
        self.assertAlmostEqual(params.exit_duration, DEFAULT_EXIT_DURATION)
        self.assertEqual(panel._sliders["points"][1].text(), "60,000")
        self.assertEqual(len(self.changes), 1)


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
        panel = self.make_panel(SwarmParams(points=10 ** 7, duration=99.0))
        self.assertEqual(panel._sliders["points"][0].value(), 200)
        self.assertEqual(panel._sliders["points"][1].text(), "200,000")
        self.assertEqual(panel._sliders["duration"][0].value(), 60)

    def test_unknown_slider_name_is_ignored(self):
        panel = self.make_panel()
        panel._on_slider_changed("does_not_exist")
        self.assertEqual(self.changes, [])

    def test_set_params_rebinds_to_another_object_without_emitting(self):
        panel = self.make_panel(SwarmParams(points=30000))
        replacement = SwarmParams(points=5000, enabled=False)
        panel.set_params(replacement)
        self.assertIs(panel.params, replacement)
        self.assertEqual(panel._sliders["points"][0].value(), 5)
        self.assertFalse(panel.switch_enabled.isChecked())
        self.assertEqual(self.changes, [])
        panel._sliders["points"][0].setValue(9)
        self.assertEqual(replacement.points, 9000)


if __name__ == "__main__":
    unittest.main()
