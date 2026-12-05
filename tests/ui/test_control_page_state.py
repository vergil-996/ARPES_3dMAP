import copy
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtCore import Qt
from PyQt5.QtTest import QTest
from PyQt5.QtWidgets import QApplication, QLabel

from bandscope.core.display_style import new_render_quality
from bandscope.processing.compute_backends import BackendManager
from bandscope.processing.denoise_config import SG_METHOD_NAME
from bandscope.ui.blank_control_page import BlankControlPage
from bandscope.ui.page_render_control import RenderControlPage
from bandscope.app.qt_bootstrap import configure_qt_plugin_path
from bandscope.ui.settings_dialog import SettingsDialog
from bandscope.ui.timeline_bar import TimelineBar


configure_qt_plugin_path()


class ControlPageStateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_render_state_round_trip_preserves_controls(self):
        page = RenderControlPage()
        page.s_low.setValue(13)
        page.s_gamma.setValue(47)
        page.s_up.setValue(91)
        page.denoise_pipeline.restore_state({"nodes": [
            {
                "id": "sg-first",
                "label": SG_METHOD_NAME,
                "params": {"window_length": 9, "polyorder": 3, "smoothing_axis": "kx"},
                "enabled": True,
            },
            {
                "id": "sg-second",
                "label": SG_METHOD_NAME,
                "params": {"window_length": 15, "polyorder": 2, "smoothing_axis": "ky"},
                "enabled": False,
            },
        ]})
        page.colormap_selector.set_colormap("coolwarm")
        expected = page.export_state()

        page.s_low.setValue(0)
        page.s_gamma.setValue(0)
        page.s_up.setValue(0)
        page.denoise_pipeline.restore_state({"nodes": []})
        page.colormap_selector.set_colormap("magma")
        page.restore_state(expected)

        self.assertEqual(page.export_state(), expected)
        self.assertEqual(
            page.export_state()["denoise_pipeline"]["nodes"],
            expected["denoise_pipeline"]["nodes"],
        )
        for name in ("combo_n1", "combo_n2", "combo_n3"):
            self.assertFalse(hasattr(page, name))
        self.assertEqual(page.get_selected_cmap(), "coolwarm")
        self.assertEqual(
            [slider._value_label.text() for slider in (page.s_low, page.s_gamma, page.s_up)],
            ["13", "47", "91"],
        )

    def test_canvas_bar_state_round_trip_preserves_values(self):
        bar = TimelineBar()
        bar.switch_axes.setChecked(False)
        bar_state = bar.export_state()

        bar.switch_axes.setChecked(True)
        bar.restore_state(bar_state)
        self.assertEqual(bar.export_state(), bar_state)

    def test_canvas_bar_switch_restore_moves_painted_thumb(self):
        bar = TimelineBar()
        # Simulate a user-toggle switch: logical state and painted thumb agree.
        bar.switch_axes.setChecked(True)
        bar.switch_axes.progress = 1.0
        state = bar.export_state()

        # Revert the switch; SiSwitchRefactor's setChecked only changes the
        # logical state, leaving the painted thumb out of sync.
        bar.switch_axes.setChecked(False)
        bar.switch_axes.progress = 0.0

        bar.restore_state(state)
        self.assertTrue(bar.switch_axes.isChecked())
        self.assertEqual(bar.switch_axes.progress, 1.0)

    def test_rotation_input_preserves_two_decimals_and_live_preview_text(self):
        bar = TimelineBar()
        observed = []
        bar.edit_rotation.textChanged.connect(observed.append)
        angle = 12.34
        bar.set_rotation_angle(angle)
        self.assertAlmostEqual(bar.get_rotation_angle(), angle, places=2)
        self.assertEqual(observed[-1], "12.34")
        saved = bar.export_state()
        bar.set_rotation_angle(0)
        self.assertEqual(bar.edit_rotation.text(), "0.0")
        bar.restore_state(saved)
        self.assertAlmostEqual(bar.get_rotation_angle(), angle, places=2)

    def test_legacy_processing_state_restores_single_render_page(self):
        from tests.support.view_recipe import control_window

        window = control_window()
        self.addCleanup(window.close)
        legacy = copy.deepcopy(window._capture_control_state())
        legacy["active_control_tab"] = 1
        legacy["data_process"] = {
            "combo_other": {"index": 2, "key": "builtin:edc_curve", "text": "单条 EDC 曲线"}
        }
        pages_before = list(window.left_workspace.page_specs)

        window.initial_control_state = legacy
        window._restore_initial_controls_after_load()

        self.assertEqual(window.page_container.count(), 1)
        self.assertEqual(window.page_container.currentIndex(), 0)
        self.assertIs(window.page_container.widget(0), window.page_render)
        self.assertFalse(hasattr(window, "btn_page2"))
        self.assertFalse(hasattr(window, "button_group"))
        self.assertFalse(hasattr(window, "_control_page_buttons"))
        self.assertFalse(hasattr(window, "page_data"))
        self.assertNotIn("data_process", window._capture_control_state())
        self.assertEqual(list(window.left_workspace.page_specs), pages_before)

    def test_ctrl_2_shortcut_is_removed(self):
        from tests.support.view_recipe import control_window

        window = control_window()
        self.addCleanup(window.close)
        shortcuts = {shortcut.key().toString() for shortcut in window._global_shortcuts}
        self.assertIn("Ctrl+1", shortcuts)
        self.assertNotIn("Ctrl+2", shortcuts)
        current_index = window.page_container.currentIndex()
        pages_before = list(window.left_workspace.page_specs)

        QTest.keyClick(window, Qt.Key_2, Qt.ControlModifier)
        QApplication.processEvents()

        self.assertEqual(window.page_container.currentIndex(), current_index)
        self.assertEqual(list(window.left_workspace.page_specs), pages_before)

    def test_waterfall_step_controls_moved_out_of_the_shared_page(self):
        # 瀑布图步长已随插件迁移：空白控制页不再保留步长控件与状态，
        # 相关编辑与默认值由插件管理条目后的「设置」入口里的插件面板负责。
        blank = BlankControlPage()
        self.assertFalse(hasattr(blank, "waterfall_step_box"))
        self.assertNotIn("waterfall", blank.export_state())

    def test_colormap_selector_is_the_only_entry_in_the_levels_card(self):
        page = RenderControlPage()
        self.addCleanup(page.deleteLater)
        self.assertEqual(page.get_selected_cmap(), "magma")
        self.assertEqual(page.colormap_selector.current_colormap(), "magma")
        self.assertEqual(page.export_state()["combo_cmap"], "magma")
        for name in ("combo_cmap", "btn_apply_cmap", "grp_cmap"):
            with self.subTest(name=name):
                self.assertFalse(hasattr(page, name))
        card_titles = [group.toggle_button.text() for group in page._adaptive_groups]
        self.assertNotIn("色带选择", card_titles)
        self.assertIn("色阶", card_titles)
        # 菜单首两项与 coolwarm 唯一性由 tests.ui.test_colormap_selector 覆盖。
        self.assertEqual(page.colormap_selector.options()[:2], ["magma", "coolwarm"])

    def test_card_titles_are_short(self):
        page = RenderControlPage()
        self.addCleanup(page.deleteLater)
        titles = [group.toggle_button.text() for group in page._adaptive_groups]
        self.assertEqual(titles[:4], ["视角", "色阶", "不透明度", "去噪"])

    def test_card_toggle_buttons_are_left_aligned_like_opacity(self):
        page = RenderControlPage()
        self.addCleanup(page.deleteLater)
        page.set_camera_view_visible(True, animate=False)
        page.resize(420, 900)
        page.show()
        QApplication.processEvents()

        groups = {group.toggle_button.text(): group for group in page._adaptive_groups}
        opacity_left = groups["不透明度"].toggle_button.x()
        for title in ("视角", "色阶", "去噪"):
            with self.subTest(title=title):
                self.assertEqual(groups[title].toggle_button.x(), opacity_left)

    def test_display_target_row_precedes_levels_card_with_explicit_scopes(self):
        page = RenderControlPage()
        self.addCleanup(page.deleteLater)
        page.resize(page._min_content_width, 900)
        page.show()
        QApplication.processEvents()

        levels_card = page.levels_editor.parentWidget()
        while levels_card is not None and levels_card.metaObject().className() != "CardGroup":
            levels_card = levels_card.parentWidget()
        self.assertIsNotNone(levels_card)
        self.assertIs(page.display_target_row.parentWidget(), levels_card.parentWidget())
        self.assertFalse(levels_card.isAncestorOf(page.display_target_row))
        self.assertLess(page.display_target_label.y(), page.display_target_row.y())
        self.assertLess(page.display_target_row.y(), levels_card.y())
        self.assertEqual(page.display_target_label.text(), "显示对象")
        self.assertEqual(page.region_combo.accessibleName(), "显示对象")
        self.assertEqual(page.region_combo._title, "")
        for index in range(page.region_combo.count()):
            page.region_combo.setCurrentIndex(index)
            edit = page.region_combo.lineEdit()
            remaining = edit._calcTextRect().width() - edit.fontMetrics().horizontalAdvance(edit.text())
            self.assertGreaterEqual(remaining, 72)
        self.assertTrue(page.display_target_row.rect().contains(page.btn_lock.geometry()))

        self.assertIn("全部显示对象共用同一输出色带", page.colormap_selector.toolTip())

    def test_denoise_scope_label_is_removed_without_layout_placeholder(self):
        page = RenderControlPage()
        self.addCleanup(page.deleteLater)
        denoise_card = next(
            group for group in page._adaptive_groups if group.toggle_button.text() == "去噪"
        )

        self.assertFalse(hasattr(page, "denoise_scope_label"))
        self.assertNotIn(
            "当前数据范围 · 全局共享",
            [label.text() for label in denoise_card.findChildren(QLabel)],
        )
        self.assertEqual(denoise_card.body.count(), 1)
        pipeline_row = denoise_card.body.itemAt(0).layout()
        self.assertIsNotNone(pipeline_row)
        self.assertGreaterEqual(pipeline_row.indexOf(page.denoise_pipeline), 0)

    def test_view_settings_header_is_removed(self):
        from tests.support.view_recipe import control_window

        window = control_window()
        self.addCleanup(window.close)
        self.assertFalse(hasattr(window, "control_panel_title"))
        self.assertEqual(window.right_panel.layout().indexOf(window.page_container), 0)

    def test_colormap_header_fits_the_longest_name_in_a_narrow_card(self):
        page = RenderControlPage()
        self.addCleanup(page.deleteLater)
        page.resize(336, 900)
        page.show()
        page.colormap_selector.set_colormap("twilight_shifted")
        selector = page.colormap_selector
        required = (
            selector.title_label.fontMetrics().horizontalAdvance(selector.title_label.text())
            + selector.name_label.fontMetrics().horizontalAdvance(selector.name_label.text())
            + selector.arrow_label.fontMetrics().horizontalAdvance(selector.arrow_label.text())
            + 3 * 6
        )
        self.assertGreaterEqual(selector.width(), required)
        self.assertLessEqual(selector.width(), page.width())
        self.assertEqual(selector.width(), page.colormap_range_editor.width())

    def test_settings_dialog_excludes_global_denoise_and_keeps_management_entries(self):
        settings = SettingsDialog(BackendManager("CPU"), new_render_quality())
        self.addCleanup(settings.close)

        items = [settings.navigation.topLevelItem(i) for i in range(settings.navigation.topLevelItemCount())]
        labels = []
        while items:
            item = items.pop()
            labels.append(item.text(0))
            items.extend(item.child(i) for i in range(item.childCount()))
        self.assertNotIn("去噪参数", labels)
        self.assertFalse(hasattr(settings, "denoise"))

        for key, title in (("plugins", "插件管理"), ("updates", "更新设置")):
            with self.subTest(entry=title):
                self.assertTrue(settings.select_page(key))
                current = settings.navigation.currentItem()
                self.assertEqual(current.text(0), title)
                self.assertTrue(current.flags() & Qt.ItemIsEnabled)


if __name__ == "__main__":
    unittest.main()
