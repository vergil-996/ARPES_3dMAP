# -*- coding: utf-8 -*-
"""专注画布：多视图下放大当前视图为唯一视图，再点一次回到多视图。

走真实窗口（``control_window``）：真实的主窗口、页面树、网格与每视图工具条，
只有画布绘制与网络更新是替身；数据用合成的 npz，不依赖本机实验文件。
"""
import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PyQt5.QtWidgets import QApplication

from tests.support.view_recipe import control_window, synthetic_npz


class FocusZoomToolTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "source.npz"
        synthetic_npz(self.path, seed=7)
        self.window = control_window()
        self.addCleanup(self.window.close)
        self.assertTrue(self.window.load_data(str(self.path)))
        self.workspace = self.window.left_workspace
        self.grid = self.workspace.view_grid
        self.page_a = self._slice_page("切片 A")
        self.page_b = self._slice_page("切片 B")

    def _slice_page(self, title, source_page_id=None):
        # 派生页不能再当切片来源：默认用当前页，另起一页时显式给来源页。
        source = (
            self.workspace.page_by_id(source_page_id)
            if source_page_id is not None
            else self.workspace.current_spec()
        )
        spec = self.window._build_canvas_axis_slice_spec(source, 2)
        self.assertIsNotNone(spec)
        spec.title = title
        return self.workspace.add_page_inactive(spec)

    def overlays(self):
        return [
            surfaces.canvas_tool_overlay
            for surfaces in self.window.__dict__["_view_surfaces"].values()
        ]

    def click_focus_tool(self):
        """按当前活动视图工具条上的专注画布按钮（真实点击链路）。"""
        self.window.canvas_tool_overlay.focus_button.click()

    def test_single_view_hides_the_focus_tool_and_keeps_sidebars(self):
        self.assertEqual(len(self.workspace.view_order), 1)
        for overlay in self.overlays():
            self.assertTrue(overlay.focus_button.isHidden())

        self.window._set_canvas_focus_mode(True)

        self.assertFalse(self.grid.is_zoomed())
        self.assertFalse(self.window.right_panel.isHidden())
        self.assertFalse(self.workspace.page_tree.isHidden())

    def test_zoom_shows_only_the_active_view_and_a_second_click_restores(self):
        self.workspace.open_view_for_page(self.page_a.page_id)
        self.assertEqual(len(self.workspace.view_order), 2)
        active = self.workspace.active_view_id
        for overlay in self.overlays():
            self.assertFalse(overlay.focus_button.isHidden())
            self.assertFalse(overlay.focus_button.isChecked())

        self.click_focus_tool()

        self.assertTrue(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), [active])
        self.assertEqual(self.grid.view_ids(), list(self.workspace.view_order))
        # 放大不再隐藏分析与页面侧栏。
        self.assertFalse(self.window.right_panel.isHidden())
        self.assertFalse(self.workspace.page_tree.isHidden())
        for overlay in self.overlays():
            self.assertTrue(overlay.focus_button.isChecked())

        self.click_focus_tool()

        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), list(self.workspace.view_order))
        self.assertEqual(self.workspace.active_view_id, active)
        for overlay in self.overlays():
            self.assertFalse(overlay.focus_button.isChecked())

    def test_zoomed_label_with_a_view_switches_to_it_and_restore_focuses_it(self):
        view_a = self.workspace.open_view_for_page(self.page_a.page_id)
        view_b = self.workspace.open_view_for_page(self.page_b.page_id)
        self.workspace.activate_view(view_a)
        self.click_focus_tool()
        self.assertEqual(self.grid.visible_view_ids(), [view_a])

        self.workspace.page_tree.page_activated.emit(self.page_b.page_id)

        self.assertTrue(self.grid.is_zoomed())
        self.assertEqual(self.workspace.active_view_id, view_b)
        self.assertEqual(self.grid.visible_view_ids(), [view_b])
        # 放大前的多视图布局没有被改写。
        self.assertEqual(self.workspace.views[view_a].page_id, self.page_a.page_id)

        self.click_focus_tool()

        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.workspace.active_view_id, view_b)
        self.assertEqual(self.grid.visible_view_ids(), list(self.workspace.view_order))
        self.assertEqual(len(self.workspace.view_order), 3)

    def test_zoomed_label_without_a_view_rebinds_the_zoomed_view(self):
        view_a = self.workspace.open_view_for_page(self.page_a.page_id)
        view_b = self.workspace.open_view_for_page(self.page_b.page_id)
        page_c = self._slice_page("切片 C", self.workspace.home_page_id)
        self.workspace.activate_view(view_a)
        self.click_focus_tool()

        self.workspace.page_tree.page_activated.emit(page_c.page_id)

        self.assertTrue(self.grid.is_zoomed())
        self.assertEqual(self.workspace.active_view_id, view_a)
        self.assertEqual(self.workspace.views[view_a].page_id, page_c.page_id)
        self.assertEqual(self.workspace.views[view_b].page_id, self.page_b.page_id)
        self.assertEqual(self.grid.visible_view_ids(), [view_a])

        self.click_focus_tool()

        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.workspace.active_view_id, view_a)
        self.assertEqual(self.grid.visible_view_ids(), list(self.workspace.view_order))

    def test_zoomed_group_label_follows_the_same_rules(self):
        # 分组副本属于当前数据源时，点它的标签与普通标签同路：没有视图就重绑当前视图。
        view_a = self.workspace.open_view_for_page(self.page_a.page_id)
        group = self.workspace.create_group("收藏")
        copied = self.workspace.copy_page_to_group(self.page_a.page_id, group.group_id)
        self.workspace.activate_view(view_a)
        self.click_focus_tool()

        self.workspace.page_tree.page_activated.emit(copied.page_id)

        self.assertTrue(self.grid.is_zoomed())
        self.assertEqual(self.workspace.active_view_id, view_a)
        self.assertEqual(self.workspace.views[view_a].page_id, copied.page_id)
        self.assertEqual(self.grid.visible_view_ids(), [view_a])

    def test_switching_the_source_while_zoomed_exits_zoom_and_hides_the_tool(self):
        self.workspace.open_view_for_page(self.page_a.page_id)
        self.click_focus_tool()
        self.assertTrue(self.grid.is_zoomed())

        # 换源先摘掉来源树：引用旧页面的视图全部关闭。
        self.workspace.detach_source_state()

        self.assertFalse(self.grid.is_zoomed())
        self.assertEqual(self.grid.visible_view_ids(), [])
        for overlay in self.overlays():
            self.assertTrue(overlay.focus_button.isHidden())
            self.assertFalse(overlay.focus_button.isChecked())

    def test_reopening_after_closing_the_last_view_keeps_the_surface_visible(self):
        # 视图全关掉再打开：网格没被通知停靠，旧键还指着同一套渲染面。
        self.workspace.close_view(self.workspace.view_order[0])
        self.assertEqual(self.workspace.view_order, [])

        reopened = self.workspace.open_view_for_page(self.workspace.home_page_id)

        self.assertEqual(len(self.workspace.view_order), 1)
        self.assertFalse(self.window.view_surfaces(reopened).stack.isHidden())
        self.assertEqual(self.grid.visible_view_ids(), [reopened])

        # 再开一个视图并放大：活动视图的渲染面仍然要显示。
        self.workspace.open_view_for_page(self.page_a.page_id)
        self.workspace.activate_view(reopened)
        self.click_focus_tool()

        self.assertTrue(self.grid.is_zoomed())
        self.assertFalse(self.window.view_surfaces(reopened).stack.isHidden())

    def test_closing_down_to_one_view_exits_zoom_and_hides_the_tool(self):
        view_a = self.workspace.open_view_for_page(self.page_a.page_id)
        self.click_focus_tool()
        self.assertTrue(self.grid.is_zoomed())

        self.workspace.close_view(view_a)

        self.assertEqual(len(self.workspace.view_order), 1)
        self.assertFalse(self.grid.is_zoomed())
        for overlay in self.overlays():
            self.assertTrue(overlay.focus_button.isHidden())
            self.assertFalse(overlay.focus_button.isChecked())


if __name__ == "__main__":
    unittest.main()
