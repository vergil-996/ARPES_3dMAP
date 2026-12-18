# -*- coding: utf-8 -*-
"""框选工具与 1.x 的交互对齐：开关语义、新增范围、左键轻点落点与 E/T 可用矩阵。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from bandscope.contracts.canvas import EventAction
from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    PATH_SLICE_PAGE_KIND,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
)
from bandscope.builtin.spectral_analysis.common import (
    PAGE_KIND_EDC,
    can_create_edc_page,
    can_create_slice_dos_page,
)
from tests.builtin.test_crop_selection_support import CropFixture


class ToggleAndNewRegionParityTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture()
        self.addCleanup(self.fx.close)
        self.fx.add_map_view("v1", "p1")

    def test_selection_toggle_only_switches_mode_without_popup(self):
        selection_button = self.fx.make_toolbar_widget(SELECTION_ANCHOR_ID)
        crop_button = self.fx.make_toolbar_widget(CROP_ANCHOR_ID)
        self.addCleanup(selection_button.deleteLater)
        self.addCleanup(crop_button.deleteLater)

        selection_button.click()
        self.assertEqual(self.fx.active_tool("v1").tool_id, SELECTION_TOOL_ID)
        self.assertTrue(selection_button.isChecked())
        self.assertFalse(self.fx.manager.selection_controller.popup.isVisible())

        # 裁剪工具保持 1.x 行为：打开即给出范围浮窗。
        crop_button.click()
        self.assertEqual(self.fx.active_tool("v1").tool_id, CROP_TOOL_ID)
        self.assertTrue(self.fx.manager.crop_controller.popup.isVisible())
        self.assertFalse(selection_button.isChecked())

        # 两个工具互斥：切回框选后裁剪浮窗收起、按钮同步。
        selection_button.click()
        self.assertEqual(self.fx.active_tool("v1").tool_id, SELECTION_TOOL_ID)
        self.assertFalse(self.fx.manager.crop_controller.popup.isVisible())
        self.assertTrue(selection_button.isChecked())
        self.assertFalse(crop_button.isChecked())

    def test_new_region_with_tool_off_creates_exactly_one_box(self):
        self.assertIsNone(self.fx.active_tool("v1"))
        first = self.fx.manager.menu_add_selection()
        self.assertEqual(first, 1)
        self.assertEqual(self.fx.active_tool("v1").tool_id, SELECTION_TOOL_ID)
        entries = self.fx.manager.selection_controller.entries_for_page("p1")
        self.assertEqual([entry.selection_id for entry in entries], [1])

        second = self.fx.manager.menu_add_selection()
        self.assertEqual(second, 2)
        entries = self.fx.manager.selection_controller.entries_for_page("p1")
        self.assertEqual([entry.selection_id for entry in entries], [1, 2])

    def test_numbering_refills_smallest_free_id(self):
        self.fx.activate_tool("v1", SELECTION_TOOL_ID)
        controller = self.fx.manager.selection_controller
        self.assertEqual(self.fx.manager.menu_add_selection(), 2)
        self.assertEqual(self.fx.manager.menu_add_selection(), 3)
        # 删掉中间的 Z2：下一次新建复填最小空闲号，而不是接着往上排。
        self.assertTrue(controller.activate_selection(2))
        self.assertTrue(self.fx.manager.menu_remove_selection())
        self.assertEqual(
            [entry.selection_id for entry in controller.entries_for_page("p1")], [1, 3]
        )
        self.assertEqual(self.fx.manager.menu_add_selection(), 2)
        self.assertEqual(
            sorted(entry.selection_id for entry in controller.entries_for_page("p1")),
            [1, 2, 3],
        )


class LightTapPopupParityTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture()
        self.addCleanup(self.fx.close)
        self.fx.add_map_view("v1", "p1")
        self.assertTrue(self.fx.activate_tool("v1", CROP_TOOL_ID))
        self.popup = self.fx.manager.crop_controller.popup
        self.popup.hide()

    def _press(self, viewport_xy):
        return self.fx.pointer_2d(
            "v1",
            "p1",
            "press",
            data_xy=(2.0, 30.0),
            viewport_xy=viewport_xy,
            hit_overlay_id="crop_selection:crop:box",
        )

    def _light_tap(self, viewport_xy):
        self.fx.dispatch("v1", self._press(viewport_xy))
        release = self.fx.pointer_2d(
            "v1", "p1", "release", data_xy=(2.0, 30.0), viewport_xy=viewport_xy
        )
        return self.fx.dispatch("v1", release)

    def test_light_tap_opens_popup_at_cursor_position(self):
        from PyQt5.QtGui import QCursor

        cursor = QCursor.pos()
        self.assertIs(self._light_tap((120.0, 90.0)), EventAction.CONSUME)
        self.assertTrue(self.popup.isVisible())
        # 落点是全局光标位置（真实鼠标输入时即抬起点），按屏幕可用区夹紧。
        self.assertEqual(self.popup.pos(), self.popup._clamp_position(cursor))

    def test_popup_position_is_clamped_to_screen(self):
        from PyQt5.QtWidgets import QApplication

        area = QApplication.primaryScreen().availableGeometry()
        self._light_tap((120.0, 90.0))
        self.assertTrue(self.popup.isVisible())
        pos = self.popup.pos()
        self.assertGreaterEqual(pos.x(), area.left())
        self.assertGreaterEqual(pos.y(), area.top())
        self.assertLessEqual(pos.x() + self.popup.width() - 1, area.right())
        self.assertLessEqual(pos.y() + self.popup.height() - 1, area.bottom())

    def test_toolbar_toggle_opens_popup_near_tool_button(self):
        self.assertTrue(self.fx.manager.show_popup_for_view("v1"))
        self.assertTrue(self.popup.isVisible())

    def test_drag_and_right_click_never_open_popup(self):
        self.fx.dispatch("v1", self._press((100.0, 100.0)))
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "move", data_xy=(2.2, 30.5), viewport_xy=(130.0, 130.0), button="none"
            ),
        )
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "release", data_xy=(2.2, 30.5), viewport_xy=(130.0, 130.0)
            ),
        )
        self.assertFalse(self.popup.isVisible())
        right = self.fx.pointer_2d(
            "v1",
            "p1",
            "press",
            data_xy=(2.0, 30.0),
            viewport_xy=(100.0, 100.0),
            button="right",
            hit_overlay_id="crop_selection:crop:box",
        )
        self.assertIs(self.fx.dispatch("v1", right), EventAction.PASS_THROUGH)
        self.assertFalse(self.popup.isVisible())


class SelectionPanelActionRuleTests(unittest.TestCase):
    """1.x 逐页可用条件（G5-002）：E 主页或任一轴积分页；T 另需至少两个扫描帧。"""

    def test_edc_and_slice_dos_matrix(self):
        cases = (
            ("builtin:home", {}, 25, True, True),
            ("builtin:home", {}, 1, True, False),
            ("builtin:axis_integral", {"axis_index": 0}, 25, True, True),
            ("builtin:axis_integral", {"axis_index": 1}, 25, True, True),
            ("builtin:axis_integral", {"axis_index": 2}, 25, True, True),
            ("builtin:axis_integral", {"axis_index": 3}, 25, False, False),
            ("builtin:axis_integral", {}, 25, False, False),
            ("builtin:axis_integral_crop", {"axis_index": "E"}, 25, True, True),
            (PATH_SLICE_PAGE_KIND, {}, 25, False, False),
            (PAGE_KIND_EDC, {}, 25, False, False),
        )
        for kind, params, frames, edc, slice_dos in cases:
            with self.subTest(kind=kind, params=params, frames=frames):
                self.assertEqual(can_create_edc_page(kind, params), edc)
                self.assertEqual(can_create_slice_dos_page(kind, params, frames), slice_dos)


class ThreeDBoxDragAndDimmingParityTests(unittest.TestCase):
    """3D 裁剪/框选交互盒对齐 1.x：无界拖动、12px 手柄半径与体数据变暗。"""

    def setUp(self):
        self.fx = CropFixture()
        self.addCleanup(self.fx.close)
        self.fx.add_volume_view("v3", "p3")

    def test_3d_crop_box_sets_dim_volume_and_12px_handles_and_drags_outside_bounds(self):
        from bandscope.contracts.canvas import Box3D, Handle3D, PointerEvent3D, RaySegment3D

        self.assertTrue(self.fx.activate_tool("v3", CROP_TOOL_ID))
        items = self.fx.layers("v3")
        boxes = [item for item in items if isinstance(item, Box3D)]
        handles = [item for item in items if isinstance(item, Handle3D)]
        self.assertEqual(len(boxes), 1)
        self.assertTrue(boxes[0].style.dim_volume)
        self.assertEqual(len(handles), 7)
        self.assertTrue(all(h.radius_px >= 12.0 for h in handles))

        before = self.fx.manager.crop_controller.selection_for_page("p3")
        self.assertIsNotNone(before)
        x1_before = before.bounds[1]
        # 拖 x1 面手柄超过原体数据上界，必须平稳外推而非卡死或跳变。
        press = PointerEvent3D(
            view_id="v3",
            page_id="p3",
            phase="press",
            button="left",
            modifiers=frozenset(),
            viewport_xy=(400.0, 300.0),
            ray=RaySegment3D(origin_world=(0.5, 0.0, -5.0), direction_world=(0.0, 0.0, 1.0)),
            hit_overlay_id="crop_selection:crop:box",
            hit_handle_id="crop_selection:crop:handle:x1",
            display_scope="single_frame",
            frame_index=0,
        )
        move = PointerEvent3D(
            view_id="v3",
            page_id="p3",
            phase="move",
            button="left",
            modifiers=frozenset(),
            viewport_xy=(440.0, 300.0),
            ray=RaySegment3D(origin_world=(0.8, 0.0, -5.0), direction_world=(0.0, 0.0, 1.0)),
            display_scope="single_frame",
            frame_index=0,
        )
        release = PointerEvent3D(
            view_id="v3",
            page_id="p3",
            phase="release",
            button="left",
            modifiers=frozenset(),
            viewport_xy=(440.0, 300.0),
            ray=RaySegment3D(origin_world=(0.8, 0.0, -5.0), direction_world=(0.0, 0.0, 1.0)),
            display_scope="single_frame",
            frame_index=0,
        )
        self.assertIs(self.fx.dispatch("v3", press), EventAction.CONSUME)
        self.assertIs(self.fx.dispatch("v3", move), EventAction.CONSUME)
        self.assertIs(self.fx.dispatch("v3", release), EventAction.CONSUME)
        after = self.fx.manager.crop_controller.selection_for_page("p3")
        self.assertGreater(after.bounds[1], x1_before)
        # 域外平移整个盒子（拖中心手柄 c）。
        x0_after_resize, x1_after_resize = after.bounds[0], after.bounds[1]
        c_press = PointerEvent3D(
            view_id="v3",
            page_id="p3",
            phase="press",
            button="left",
            modifiers=frozenset(),
            viewport_xy=(400.0, 300.0),
            ray=RaySegment3D(origin_world=(0.0, 0.0, -5.0), direction_world=(0.0, 0.0, 1.0)),
            hit_overlay_id="crop_selection:crop:box",
            hit_handle_id="crop_selection:crop:handle:c",
            display_scope="single_frame",
            frame_index=0,
        )
        c_move = PointerEvent3D(
            view_id="v3",
            page_id="p3",
            phase="move",
            button="left",
            modifiers=frozenset(),
            viewport_xy=(430.0, 300.0),
            ray=RaySegment3D(origin_world=(0.2, 0.0, -5.0), direction_world=(0.0, 0.0, 1.0)),
            display_scope="single_frame",
            frame_index=0,
        )
        c_release = PointerEvent3D(
            view_id="v3",
            page_id="p3",
            phase="release",
            button="left",
            modifiers=frozenset(),
            viewport_xy=(430.0, 300.0),
            ray=RaySegment3D(origin_world=(0.2, 0.0, -5.0), direction_world=(0.0, 0.0, 1.0)),
            display_scope="single_frame",
            frame_index=0,
        )
        self.assertIs(self.fx.dispatch("v3", c_press), EventAction.CONSUME)
        self.assertIs(self.fx.dispatch("v3", c_move), EventAction.CONSUME)
        self.assertIs(self.fx.dispatch("v3", c_release), EventAction.CONSUME)
        moved = self.fx.manager.crop_controller.selection_for_page("p3")
        self.assertGreater(moved.bounds[0], x0_after_resize)
        self.assertGreater(moved.bounds[1], x1_after_resize)
        self.assertAlmostEqual(
            moved.bounds[1] - moved.bounds[0], x1_after_resize - x0_after_resize, places=5
        )


if __name__ == "__main__":
    unittest.main()
