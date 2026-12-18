# -*- coding: utf-8 -*-
"""R6B-CropSelection：2D/3D 原图工具、叠加层与指针交互（新架构等价覆盖）。"""
from __future__ import annotations

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.canvas import (
    Box3D,
    EventAction,
    Handle2D,
    Handle3D,
    Label3D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.services import (
    EVENT_KERNEL_PLUGIN_DEACTIVATED,
)
from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    EVENT_DRAFT_CHANGED,
    EVENT_ENTRIES_CHANGED,
    EVENT_SELECTION_CHANGED,
    EVENT_TOOL_ACTIVATED,
    EVENT_TOOL_DEACTIVATED,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
)
from tests.builtin.test_crop_selection_support import (
    CropFixture,
    make_map_snapshot,
    make_volume_snapshot,
)


class CropToolOverlayTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture()
        self.addCleanup(self.fx.close)

    def test_crop_tool_opens_single_unnamed_box_with_nine_handles_and_no_label(self):
        self.fx.add_map_view("v1", "p1")
        self.assertTrue(self.fx.activate_tool("v1", CROP_TOOL_ID))
        self.assertIs(self.fx.active_tool("v1").tool_id, CROP_TOOL_ID)
        draft = self.fx.manager.crop_controller.selection_for_page("p1")
        self.assertIsNotNone(draft)
        self.assertEqual(draft.bounds, (0.5, 4.5, 14.0, 46.0))
        self.assertEqual(self.fx.manager.crop_controller.selection, draft)
        types = self.fx.overlay_types("v1")
        self.assertEqual(types.count("Rect2D"), 1)
        self.assertEqual(types.count("Handle2D"), 9)
        self.assertEqual(types.count("Text2D"), 0)
        self.assertEqual(types.count("Label3D"), 0)
        box = self.fx.overlay_by_id("v1", "crop_selection:crop:box")
        self.assertIsInstance(box, Rect2D)
        self.assertEqual((box.x0, box.y0, box.x1, box.y1), (0.5, 14.0, 4.5, 46.0))
        handles = [item for item in self.fx.layers("v1") if isinstance(item, Handle2D)]
        self.assertEqual(
            {item.hit_id for item in handles},
            {
                "crop_selection:crop:handle:x0y0",
                "crop_selection:crop:handle:x1y0",
                "crop_selection:crop:handle:x1y1",
                "crop_selection:crop:handle:x0y1",
                "crop_selection:crop:handle:x0",
                "crop_selection:crop:handle:x1",
                "crop_selection:crop:handle:y0",
                "crop_selection:crop:handle:y1",
                "crop_selection:crop:handle:c",
            },
        )
        # 叠加层归属由调用方上下文绑定到本插件，而非 anonymous。
        self.assertIn("builtin.crop_selection", self.fx.canvas._overlays.owners_for_view("v1"))
        events = self.fx.kernel.events(EVENT_TOOL_ACTIVATED)
        self.assertTrue(events)
        self.assertEqual(events[-1][1]["tool_id"], CROP_TOOL_ID)

    def test_deactivate_clears_overlay_but_keeps_saved_draft_per_page(self):
        self.fx.add_map_view("v1", "p1")
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        draft = self.fx.manager.crop_controller.selection
        self.fx.deactivate_tool("v1", "esc")
        self.assertIsNone(self.fx.active_tool("v1"))
        self.assertEqual(self.fx.layers("v1"), [])
        self.assertEqual(self.fx.manager.crop_controller.selection, None)
        self.assertEqual(self.fx.manager.crop_controller.selection_for_page("p1"), draft)
        events = self.fx.kernel.events(EVENT_TOOL_DEACTIVATED)
        self.assertEqual(events[-1][1]["reason"], "esc")
        # 重新激活恢复同一草稿（每页最多一个，不重复创建）。
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        self.assertEqual(self.fx.manager.crop_controller.selection, draft)

    def test_crop_and_selection_tools_strictly_preempt_each_other(self):
        self.fx.add_map_view("v1", "p1")
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        self.assertEqual(self.fx.overlay_types("v1").count("Rect2D"), 1)
        # 激活框选：画布互斥组抢占裁剪工具，裁剪叠加层清空。
        self.assertTrue(self.fx.activate_tool("v1", SELECTION_TOOL_ID))
        self.assertEqual(self.fx.active_tool("v1").tool_id, SELECTION_TOOL_ID)
        self.assertFalse(self.fx.manager.crop_controller.enabled)
        self.assertTrue(self.fx.manager.selection_controller.enabled)
        ids = self.fx.overlay_ids("v1")
        self.assertIn("crop_selection:selection:1:box", ids)
        self.assertNotIn("crop_selection:crop:box", ids)
        self.assertEqual(self.fx.overlay_types("v1").count("Rect2D"), 1)
        self.assertEqual(self.fx.overlay_types("v1").count("Text2D"), 1)
        self.assertEqual(self.fx.overlay_types("v1").count("Handle2D"), 9)
        label = self.fx.overlay_by_id("v1", "crop_selection:selection:1:label")
        self.assertIsInstance(label, Text2D)
        self.assertEqual(label.text, "Z1")
        deactivated = self.fx.kernel.events(EVENT_TOOL_DEACTIVATED)
        self.assertEqual(deactivated[-1][1]["tool_id"], CROP_TOOL_ID)
        self.assertEqual(deactivated[-1][1]["reason"], "preempted")

        # 再从框选切回裁剪：框选条目仍留在页级存储中，只是叠加层隐藏。
        self.assertTrue(self.fx.activate_tool("v1", CROP_TOOL_ID))
        self.assertEqual(self.fx.active_tool("v1").tool_id, CROP_TOOL_ID)
        self.assertTrue(self.fx.manager.crop_controller.enabled)
        self.assertFalse(self.fx.manager.selection_controller.enabled)
        ids = self.fx.overlay_ids("v1")
        self.assertIn("crop_selection:crop:box", ids)
        self.assertNotIn("crop_selection:selection:1:box", ids)
        self.assertEqual(len(self.fx.manager.selection_controller.entries_for_page("p1")), 1)
        self.assertEqual(self.fx.manager.selection_controller.active_selection_id, None)
        # 重新激活框选恢复原编号和活动框，不额外分配。
        self.fx.activate_tool("v1", SELECTION_TOOL_ID)
        self.assertEqual(self.fx.manager.selection_controller.active_selection_id, 1)
        self.assertEqual(
            [entry.selection_id for entry in self.fx.manager.selection_controller.entries_for_page("p1")],
            [1],
        )

    def test_crop_tool_on_view_without_data_passes_events_and_cleans_up(self):
        # 未挂载画布视图的空槽无法激活工具，不产生半残留。
        self.fx.workspace.add_empty_view("v-empty")
        self.assertFalse(self.fx.activate_tool("v-empty", CROP_TOOL_ID))
        self.assertIsNone(self.fx.active_tool("v-empty"))
        # 已绑定页面但数据快照暂不可用时，工具可激活但按 PASS_THROUGH 放行所有事件。
        self.fx.add_map_view("v-nodata", "p-nodata")
        self.fx.data._snapshots.pop((None, "p-nodata"), None)
        self.fx.data._snapshots.pop(("v-nodata", "p-nodata"), None)
        self.fx.surface("v-nodata")._snapshot = None
        self.assertTrue(self.fx.activate_tool("v-nodata", CROP_TOOL_ID))
        self.assertEqual(self.fx.layers("v-nodata"), [])
        event = self.fx.pointer_2d("v-nodata", "p-nodata", "press", data_xy=(1.0, 1.0))
        self.assertIs(self.fx.dispatch("v-nodata", event), EventAction.PASS_THROUGH)
        self.fx.deactivate_tool("v-nodata", "esc")
        self.assertIsNone(self.fx.active_tool("v-nodata"))
        self.assertEqual(self.fx.layers("v-nodata"), [])


class Pointer2DToolTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture()
        self.addCleanup(self.fx.close)
        self.fx.add_map_view("v1", "p1")
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        self.router = self.fx.canvas._views["v1"].router

    def test_resize_move_commit_locks_camera_and_syncs_popup(self):
        press = self.fx.pointer_2d(
            "v1", "p1", "press", data_xy=(4.5, 46.0),
            viewport_xy=(200.0, 100.0),
            hit_handle_id="crop_selection:crop:handle:x1y1",
        )
        self.assertIs(self.fx.dispatch("v1", press), EventAction.CONSUME)
        self.assertTrue(self.router.camera_locked)
        self.assertTrue(self.router.camera_events[-1][0] == "blocked")
        move = self.fx.pointer_2d(
            "v1", "p1", "move", data_xy=(3.5, 40.0),
            viewport_xy=(180.0, 120.0), button="none",
        )
        self.assertIs(self.fx.dispatch("v1", move), EventAction.CONSUME)
        self.assertTrue(self.router.camera_locked)
        draft = self.fx.manager.crop_controller.selection
        self.assertEqual(draft.bounds, (0.5, 3.5, 14.0, 40.0))
        box = self.fx.overlay_by_id("v1", "crop_selection:crop:box")
        self.assertEqual((box.x0, box.y0, box.x1, box.y1), (0.5, 14.0, 3.5, 40.0))
        edits = [edit.text() for edit in self.fx.manager.crop_controller.popup.edits[:4]]
        self.assertEqual(edits, ["0.5", "3.5", "14", "40"])
        release = self.fx.pointer_2d(
            "v1", "p1", "release", data_xy=(3.5, 40.0),
            viewport_xy=(180.0, 120.0),
        )
        self.assertIs(self.fx.dispatch("v1", release), EventAction.CONSUME)
        self.assertFalse(self.router.camera_locked)
        changed = self.fx.kernel.events(EVENT_DRAFT_CHANGED)
        self.assertTrue(changed)
        self.assertEqual(tuple(changed[-1][1]["selection"]["bounds"]), (0.5, 3.5, 14.0, 40.0))

        # 整体平移：中心手柄按指针位移平移，并夹在显示轴范围内。
        center = ((0.5 + 3.5) / 2.0, (14.0 + 40.0) / 2.0)
        press = self.fx.pointer_2d(
            "v1", "p1", "press", data_xy=center, viewport_xy=(150.0, 100.0),
            hit_handle_id="crop_selection:crop:handle:c",
        )
        self.assertIs(self.fx.dispatch("v1", press), EventAction.CONSUME)
        moved = self.fx.pointer_2d(
            "v1", "p1", "move", data_xy=(center[0] + 0.5, center[1] + 2.0),
            viewport_xy=(160.0, 108.0), button="none",
        )
        self.assertIs(self.fx.dispatch("v1", moved), EventAction.CONSUME)
        self.assertEqual(
            self.fx.manager.crop_controller.selection.bounds,
            (1.0, 4.0, 16.0, 42.0),
        )
        release = self.fx.pointer_2d(
            "v1", "p1", "release", data_xy=(center[0] + 0.5, center[1] + 2.0),
            viewport_xy=(160.0, 108.0),
        )
        self.assertIs(self.fx.dispatch("v1", release), EventAction.CONSUME)

    def test_overflow_bounds_survive_drag_and_return(self):
        controller = self.fx.manager.crop_controller
        # 拖出全域后仍保留越界几何，再拖回域内。
        press = self.fx.pointer_2d(
            "v1", "p1", "press", data_xy=(0.5, 14.0), viewport_xy=(10.0, 10.0),
            hit_handle_id="crop_selection:crop:handle:x0y0",
        )
        self.fx.dispatch("v1", press)
        move = self.fx.pointer_2d(
            "v1", "p1", "move", data_xy=(-1.5, 9.0), viewport_xy=(5.0, 5.0), button="none",
        )
        self.fx.dispatch("v1", move)
        release = self.fx.pointer_2d(
            "v1", "p1", "release", data_xy=(-1.5, 9.0), viewport_xy=(5.0, 5.0),
        )
        self.fx.dispatch("v1", release)
        self.assertEqual(controller.selection.bounds, (-1.5, 4.5, 9.0, 46.0))
        box = self.fx.overlay_by_id("v1", "crop_selection:crop:box")
        self.assertLess(box.x0, 0.0)
        self.assertLess(box.y0, 10.0)

        press = self.fx.pointer_2d(
            "v1", "p1", "press", data_xy=(-1.5, 9.0), viewport_xy=(5.0, 5.0),
            hit_handle_id="crop_selection:crop:handle:x0y0",
        )
        self.fx.dispatch("v1", press)
        move = self.fx.pointer_2d(
            "v1", "p1", "move", data_xy=(1.0, 15.0), viewport_xy=(60.0, 60.0), button="none",
        )
        self.fx.dispatch("v1", move)
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d("v1", "p1", "release", data_xy=(1.0, 15.0), viewport_xy=(60.0, 60.0)),
        )
        self.assertEqual(controller.selection.bounds, (1.0, 4.5, 15.0, 46.0))

    def test_pass_through_buttons_and_light_click_popup(self):
        popup = self.fx.manager.crop_controller.popup
        popup.hide()
        # 右键/中键/滚轮与空白区都放行给画布默认相机/菜单。
        for button in ("right", "middle"):
            event = self.fx.pointer_2d(
                "v1", "p1", "press", data_xy=(2.0, 30.0), button=button,
            )
            self.assertIs(self.fx.dispatch("v1", event), EventAction.PASS_THROUGH)
        wheel = self.fx.pointer_2d(
            "v1", "p1", "wheel", data_xy=(2.0, 30.0), button="none",
        )
        self.assertIs(self.fx.dispatch("v1", wheel), EventAction.PASS_THROUGH)
        outside = self.fx.pointer_2d(
            "v1", "p1", "press", data_xy=(5.9, 49.0),
        )
        self.assertIs(self.fx.dispatch("v1", outside), EventAction.PASS_THROUGH)
        self.assertFalse(self.router.camera_locked)
        self.assertFalse(popup.isVisible())

        # 左键在盒框内轻点（位移<=4px）呼出范围浮窗。
        press = self.fx.pointer_2d(
            "v1", "p1", "press", data_xy=(2.0, 30.0), viewport_xy=(100.0, 100.0),
            hit_overlay_id="crop_selection:crop:box",
        )
        self.fx.dispatch("v1", press)
        release = self.fx.pointer_2d(
            "v1", "p1", "release", data_xy=(2.0, 30.0), viewport_xy=(101.0, 101.0),
        )
        self.assertIs(self.fx.dispatch("v1", release), EventAction.CONSUME)
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.title_label.text(), "裁剪范围")

        # 超过阈值算拖动，不呼出浮窗。
        popup.hide()
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "press", data_xy=(2.0, 30.0), viewport_xy=(100.0, 100.0),
                hit_overlay_id="crop_selection:crop:box",
            ),
        )
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "move", data_xy=(2.2, 30.5), viewport_xy=(130.0, 130.0),
                button="none",
            ),
        )
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "release", data_xy=(2.2, 30.5), viewport_xy=(130.0, 130.0),
            ),
        )
        self.assertFalse(popup.isVisible())

    def test_real_qt_mouse_and_escape_events_reach_tool(self):
        from PyQt5.QtCore import QEvent, QPointF, Qt
        from PyQt5.QtGui import QKeyEvent, QMouseEvent

        surface = self.fx.surface("v1")
        widget = surface.widget()
        center = (2.5, 30.0)
        vp = surface.map_data_to_viewport(*center)
        self.assertIsNotNone(vp)
        press = QMouseEvent(
            QEvent.MouseButtonPress, QPointF(vp[0], vp[1]),
            Qt.LeftButton, Qt.LeftButton, Qt.NoModifier,
        )
        self.fx.app.sendEvent(widget, press)
        self.assertTrue(self.router.camera_locked)
        moved_data = (3.0, 34.0)
        moved_vp = surface.map_data_to_viewport(*moved_data)
        move = QMouseEvent(
            QEvent.MouseMove, QPointF(moved_vp[0], moved_vp[1]),
            Qt.NoButton, Qt.LeftButton, Qt.NoModifier,
        )
        self.fx.app.sendEvent(widget, move)
        release = QMouseEvent(
            QEvent.MouseButtonRelease, QPointF(moved_vp[0], moved_vp[1]),
            Qt.LeftButton, Qt.NoButton, Qt.NoModifier,
        )
        self.fx.app.sendEvent(widget, release)
        self.assertFalse(self.router.camera_locked)
        bounds = self.fx.manager.crop_controller.selection.bounds
        self.assertAlmostEqual(bounds[0], 1.0, places=6)
        self.assertAlmostEqual(bounds[2], 18.0, places=6)
        escape = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        self.fx.app.sendEvent(widget, escape)
        self.assertIsNone(self.fx.active_tool("v1"))
        self.assertEqual(self.fx.layers("v1"), [])
        events = self.fx.kernel.events(EVENT_TOOL_DEACTIVATED)
        self.assertEqual(events[-1][1]["reason"], "esc")

    def test_cancel_reverts_uncommitted_drag_and_keeps_tool_active(self):
        controller = self.fx.manager.crop_controller
        start_bounds = controller.selection.bounds
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "press", data_xy=(4.5, 46.0), viewport_xy=(200.0, 100.0),
                hit_handle_id="crop_selection:crop:handle:x1y1",
            ),
        )
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "move", data_xy=(3.0, 35.0), viewport_xy=(170.0, 140.0),
                button="none",
            ),
        )
        self.assertEqual(controller.selection.bounds, (0.5, 3.0, 14.0, 35.0))
        cancel = self.fx.pointer_2d("v1", "p1", "cancel", data_xy=(3.0, 35.0), button="none")
        self.assertIs(self.fx.dispatch("v1", cancel), EventAction.PASS_THROUGH)
        self.assertEqual(controller.selection.bounds, start_bounds)
        self.assertIsNotNone(self.fx.active_tool("v1"))
        self.assertFalse(self.router.camera_locked)
        # 零宽度手势被忽略，不会写入非法选区。
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "press", data_xy=(4.5, 46.0), viewport_xy=(200.0, 100.0),
                hit_handle_id="crop_selection:crop:handle:x1y1",
            ),
        )
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "move", data_xy=(0.5, 46.0), viewport_xy=(160.0, 100.0),
                button="none",
            ),
        )
        self.assertEqual(controller.selection.bounds, start_bounds)

    def test_selection_tool_moves_inactive_box_recycles_ids_and_keeps_page_pools(self):
        self.fx.activate_tool("v1", SELECTION_TOOL_ID)
        controller = self.fx.manager.selection_controller
        self.assertEqual(controller.active_selection_id, 1)
        second = self.fx.manager.menu_add_selection()
        self.assertEqual(second, 2)
        self.assertEqual(controller.active_selection_id, 2)
        items = self.fx.layers("v1")
        self.assertEqual(sum(isinstance(item, Rect2D) for item in items), 2)
        self.assertEqual(sum(isinstance(item, Text2D) for item in items), 2)
        self.assertEqual(sum(isinstance(item, Handle2D) for item in items), 9)

        # 改名后标号叠加层同步更新。
        controller.set_name(1, "Γ点")
        labels = {
            item.id: item.text for item in self.fx.layers("v1") if isinstance(item, Text2D)
        }
        self.assertEqual(labels["crop_selection:selection:1:label"], "Γ点")
        self.assertEqual(labels["crop_selection:selection:2:label"], "Z2")

        first = controller.entry(1).selection
        cx = (first.bounds[0] + first.bounds[1]) / 2.0
        cy = (first.bounds[2] + first.bounds[3]) / 2.0
        # 左键点中非活动盒框：先激活它再整体平移，松手提交。
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "press", data_xy=(cx, cy), viewport_xy=(100.0, 100.0),
                hit_overlay_id="crop_selection:selection:1:box",
            ),
        )
        self.assertEqual(controller.active_selection_id, 1)
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "move", data_xy=(cx + 0.2, cy + 1.0), viewport_xy=(110.0, 110.0),
                button="none",
            ),
        )
        self.fx.dispatch(
            "v1",
            self.fx.pointer_2d(
                "v1", "p1", "release", data_xy=(cx + 0.2, cy + 1.0), viewport_xy=(110.0, 110.0),
            ),
        )
        moved = controller.entry(1).selection.bounds
        self.assertAlmostEqual(moved[0], first.bounds[0] + 0.2, places=6)
        self.assertAlmostEqual(moved[2], first.bounds[2] + 1.0, places=6)
        # 活动框手柄跟随新几何。
        handle = self.fx.overlay_by_id("v1", "crop_selection:selection:1:handle:c")
        self.assertIsInstance(handle, Handle2D)
        self.assertAlmostEqual(handle.data_xy[0], (moved[0] + moved[1]) / 2.0, places=6)

        third = self.fx.manager.menu_add_selection()
        self.assertEqual(third, 3)
        # 删除当前活动框后相邻框接替；再新建回收最小空闲编号 1。
        controller.activate_selection(2)
        self.assertTrue(self.fx.manager.menu_remove_selection())
        self.assertEqual(
            [entry.selection_id for entry in controller.entries_for_page("p1")], [1, 3]
        )
        self.assertEqual(controller.active_selection_id, 3)
        recycled = self.fx.manager.menu_add_selection()
        self.assertEqual(recycled, 2)
        controller.activate_selection(1)
        controller.remove_selection(1)
        controller.activate_selection(3)
        controller.remove_selection(3)
        controller.activate_selection(2)
        controller.remove_selection(2)
        self.assertEqual(controller.entries_for_page("p1"), ())
        self.assertEqual(self.fx.manager.menu_add_selection(), 1)

    def test_selection_light_click_opens_popup_and_rename_updates_label(self):
        self.fx.activate_tool("v1", SELECTION_TOOL_ID)
        popup = self.fx.manager.selection_controller.popup
        popup.hide()
        press = self.fx.pointer_2d(
            "v1", "p1", "press", data_xy=(2.5, 30.0), viewport_xy=(100.0, 100.0),
            hit_overlay_id="crop_selection:selection:1:box",
        )
        self.fx.dispatch("v1", press)
        release = self.fx.pointer_2d(
            "v1", "p1", "release", data_xy=(2.5, 30.0), viewport_xy=(102.0, 101.0),
        )
        self.assertIs(self.fx.dispatch("v1", release), EventAction.CONSUME)
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.title_label.text(), "框选范围 Z1")
        popup.name_edit.setText("峰值区")
        popup.name_edited.emit("峰值区")
        label = self.fx.overlay_by_id("v1", "crop_selection:selection:1:label")
        self.assertEqual(label.text, "峰值区")
        self.assertEqual(popup.title_label.text(), "框选范围 峰值区")
        events = self.fx.kernel.events(EVENT_ENTRIES_CHANGED)
        self.assertTrue(events)
        self.assertEqual(events[-1][1]["entries"][0]["name"], "峰值区")
        self.assertTrue(self.fx.kernel.events(EVENT_SELECTION_CHANGED))

    def test_selection_entries_are_independent_per_page_and_view(self):
        self.fx.activate_tool("v1", SELECTION_TOOL_ID)
        self.fx.manager.menu_add_selection()
        self.fx.manager.selection_controller.set_name(1, "页一")
        self.fx.add_map_view("v2", "p2", focused=False)
        # 与画布契约一致：焦点离开旧视图时活动工具会被强制取消。
        with self.fx.as_plugin():
            self.fx.canvas.set_view_focused("v1", False)
        self.fx.workspace.activate_view("v2")
        self.fx.activate_tool("v2", SELECTION_TOOL_ID)
        controller = self.fx.manager.selection_controller
        self.assertEqual(controller.active_selection_id, 1)
        self.assertEqual(controller.entries_for_page("p1")[0].name, "页一")
        self.assertEqual(controller.entries_for_page("p2")[0].name, "")
        self.assertNotEqual(
            controller.entry(1, "p1").selection.bounds,
            (0.0, 0.0, 0.0, 0.0),
        )
        # 两页各自编号从 1 开始，互不影响。
        self.assertEqual(self.fx.manager.menu_add_selection(), 2)
        self.assertEqual(len(controller.entries_for_page("p2")), 2)
        self.assertEqual(len(controller.entries_for_page("p1")), 2)
        # 切回页一并重新激活恢复页一编号与活动框。
        with self.fx.as_plugin():
            self.fx.canvas.set_view_focused("v2", False)
        self.fx.workspace.activate_view("v1")
        self.fx.activate_tool("v1", SELECTION_TOOL_ID)
        self.assertEqual(controller.page_id, "p1")
        self.assertEqual(
            [entry.selection_id for entry in controller.entries_for_page("p1")], [1, 2]
        )


class Pointer3DToolTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture()
        self.addCleanup(self.fx.close)
        self.fx.add_volume_view("v3d", "p3d")
        self.surface = self.fx.surface("v3d")
        self.router = self.fx.canvas._views["v3d"].router

    def _viewport_for(self, data_xyz):
        display = self.surface.map_data_to_display(tuple(float(v) for v in data_xyz))
        self.assertIsNotNone(display)
        return (float(display[0]), float(display[1]))

    def test_face_click_does_not_snap_to_ray_entry(self):
        from dataclasses import replace

        self.fx.activate_tool("v3d", CROP_TOOL_ID)
        before = self.fx.manager.crop_controller.selection.bounds
        position = self._viewport_for((-2.0, 1.5, 1.0))
        for phase in ("press", "release"):
            event = self.fx.pointer_3d(
                "v3d", "p3d", phase, data_xyz=(0.5, 0.0, 1.0), viewport_xy=position,
                hit_handle_id="crop_selection:crop:handle:x0",
            )
            ray = replace(event.ray, exit_data=(-2.0, 1.5, 1.0))
            self.assertIs(self.fx.dispatch("v3d", replace(event, ray=ray)), EventAction.CONSUME)
        self.assertEqual(self.fx.manager.crop_controller.selection.bounds, before)

    def test_crop_tool_3d_box_and_handles_and_pointer_resize_move(self):
        self.fx.activate_tool("v3d", CROP_TOOL_ID)
        draft = self.fx.manager.crop_controller.selection_for_page("p3d")
        self.assertEqual(draft.view, "3d")
        self.assertEqual(draft.bounds, (-2.0, 2.0, 0.0, 3.0, 0.0, 2.0))
        types = self.fx.overlay_types("v3d")
        self.assertEqual(types.count("Box3D"), 1)
        self.assertEqual(types.count("Handle3D"), 7)
        self.assertEqual(types.count("Label3D"), 0)
        self.assertEqual(types.count("Text2D"), 0)
        box = self.fx.overlay_by_id("v3d", "crop_selection:crop:box")
        self.assertIsInstance(box, Box3D)
        self.assertEqual(box.bounds_data, ((-2.0, 2.0), (0.0, 3.0), (0.0, 2.0)))

        # 通过射线与投影手柄命中 x1 面手柄并拖动。
        handle_xyz = (2.0, 1.5, 1.0)
        viewport = self._viewport_for(handle_xyz)
        press = self.fx.pointer_3d(
            "v3d", "p3d", "press", data_xyz=handle_xyz, viewport_xy=viewport,
        )
        self.assertIs(self.fx.dispatch("v3d", press), EventAction.CONSUME)
        self.assertTrue(self.router.camera_locked)
        new_point = (1.0, 1.5, 1.0)
        move = self.fx.pointer_3d(
            "v3d", "p3d", "move", data_xyz=new_point,
            viewport_xy=self._viewport_for(new_point), button="none",
        )
        self.assertIs(self.fx.dispatch("v3d", move), EventAction.CONSUME)
        updated = self.fx.manager.crop_controller.selection
        self.assertEqual(updated.bounds[1], 1.0)
        box = self.fx.overlay_by_id("v3d", "crop_selection:crop:box")
        self.assertEqual(box.bounds_data[0], (-2.0, 1.0))
        release = self.fx.pointer_3d(
            "v3d", "p3d", "release", data_xyz=new_point,
            viewport_xy=self._viewport_for(new_point),
        )
        self.assertIs(self.fx.dispatch("v3d", release), EventAction.CONSUME)
        self.assertFalse(self.router.camera_locked)

        # 中心手柄平移：所有轴同步位移。
        center = (-0.5, 1.5, 1.0)
        self.fx.dispatch(
            "v3d",
            self.fx.pointer_3d(
                "v3d", "p3d", "press", data_xyz=center, viewport_xy=self._viewport_for(center),
            ),
        )
        shifted = (0.0, 2.0, 1.5)
        self.assertIs(
            self.fx.dispatch(
                "v3d",
                self.fx.pointer_3d(
                    "v3d", "p3d", "move", data_xyz=shifted,
                    viewport_xy=self._viewport_for(shifted), button="none",
                ),
            ),
            EventAction.CONSUME,
        )
        self.fx.dispatch(
            "v3d",
            self.fx.pointer_3d(
                "v3d", "p3d", "release", data_xyz=shifted,
                viewport_xy=self._viewport_for(shifted),
            ),
        )
        moved = self.fx.manager.crop_controller.selection.bounds
        np.testing.assert_allclose(moved, (-1.5, 1.5, 0.5, 3.5, 0.5, 2.5), atol=1e-9)
        box = self.fx.overlay_by_id("v3d", "crop_selection:crop:box")
        np.testing.assert_allclose(box.bounds_data[0], (-1.5, 1.5), atol=1e-9)

    def test_3d_right_click_passes_through_and_no_selection_labels(self):
        self.fx.activate_tool("v3d", SELECTION_TOOL_ID)
        controller = self.fx.manager.selection_controller
        self.assertEqual(controller.active_selection_id, 1)
        self.assertEqual(controller.entries_for_page("p3d")[0].selection.bounds[:2], (-2.0, 2.0))
        types = self.fx.overlay_types("v3d")
        self.assertEqual(types.count("Box3D"), 1)
        # 3D 视图不绘制区域标记：盒框只有线框与手柄。
        self.assertEqual(types.count("Label3D"), 0)
        self.assertEqual(types.count("Handle3D"), 7)
        self.assertIsNone(self.fx.overlay_by_id("v3d", "crop_selection:selection:1:label"))
        second = self.fx.manager.menu_add_selection()
        self.assertEqual(second, 2)
        self.assertEqual(self.fx.overlay_types("v3d").count("Box3D"), 2)
        self.assertEqual(self.fx.overlay_types("v3d").count("Label3D"), 0)
        # 只有活动框带手柄。
        self.assertEqual(self.fx.overlay_types("v3d").count("Handle3D"), 7)
        # 改名仍写进条目（浮窗标题与 2D 标号用），只是 3D 视图不画。
        controller.set_name(2, "体积区")
        self.assertEqual(controller.selection_label(2), "体积区")
        self.assertFalse(any(isinstance(item, Label3D) for item in self.fx.layers("v3d")))

        right = self.fx.pointer_3d(
            "v3d", "p3d", "press", data_xyz=(0.0, 1.5, 1.0),
            viewport_xy=self._viewport_for((0.0, 1.5, 1.0)), button="right",
        )
        self.assertIs(self.fx.dispatch("v3d", right), EventAction.PASS_THROUGH)
        self.assertFalse(self.router.camera_locked)
        self.assertIs(self.fx.active_tool("v3d").tool_id, SELECTION_TOOL_ID)
        self.fx.deactivate_tool("v3d", "esc")
        self.assertEqual(self.fx.layers("v3d"), [])

    def test_3d_light_click_opens_that_selection_popup(self):
        self.fx.activate_tool("v3d", SELECTION_TOOL_ID)
        popup = self.fx.manager.selection_controller.popup
        popup.hide()
        center = (0.0, 1.5, 1.0)
        viewport = self._viewport_for(center)
        press = self.fx.pointer_3d(
            "v3d", "p3d", "press", data_xyz=center, viewport_xy=viewport,
        )
        self.assertIs(self.fx.dispatch("v3d", press), EventAction.CONSUME)
        release = self.fx.pointer_3d(
            "v3d", "p3d", "release", data_xyz=center,
            viewport_xy=(viewport[0] + 2.0, viewport[1]),
        )
        self.assertIs(self.fx.dispatch("v3d", release), EventAction.CONSUME)
        self.assertTrue(popup.isVisible())
        self.assertEqual(popup.title_label.text(), "框选范围 Z1")
        # 拖动超过阈值不呼出浮窗。
        popup.hide()
        self.fx.dispatch(
            "v3d",
            self.fx.pointer_3d(
                "v3d", "p3d", "press", data_xyz=center, viewport_xy=viewport,
            ),
        )
        moved = (0.2, 1.7, 1.0)
        self.fx.dispatch(
            "v3d",
            self.fx.pointer_3d(
                "v3d", "p3d", "move", data_xyz=moved,
                viewport_xy=(viewport[0] + 30.0, viewport[1] + 20.0), button="none",
            ),
        )
        self.fx.dispatch(
            "v3d",
            self.fx.pointer_3d(
                "v3d", "p3d", "release", data_xyz=moved,
                viewport_xy=(viewport[0] + 30.0, viewport[1] + 20.0),
            ),
        )
        self.assertFalse(popup.isVisible())

    def test_e_flip_draft_keeps_absolute_geometry_and_cancel_restores(self):
        snapshot = make_volume_snapshot(e_flipped=True)
        page = self.fx.add_volume_view(
            "vflip", "pflip", snapshot=snapshot, surface_model=snapshot, focused=False,
        )
        self.fx.workspace.activate_view("vflip")
        self.fx.activate_tool("vflip", CROP_TOOL_ID)
        draft = self.fx.manager.crop_controller.selection_for_page("pflip")
        self.assertTrue(draft.e_flip)
        self.assertEqual(draft.bounds, (-2.0, 2.0, 0.0, 3.0, 0.0, 2.0))
        box = self.fx.overlay_by_id("vflip", "crop_selection:crop:box")
        self.assertEqual(box.bounds_data, ((-2.0, 2.0), (0.0, 3.0), (0.0, 2.0)))
        # 取消一次未提交拖拽，几何回到起始状态。
        start = draft.bounds
        self.fx.dispatch(
            "vflip",
            self.fx.pointer_3d(
                "vflip", "pflip", "press", data_xyz=(2.0, 1.5, 1.0),
                viewport_xy=self._viewport_for((2.0, 1.5, 1.0)),
            ),
        )
        self.fx.dispatch(
            "vflip",
            self.fx.pointer_3d(
                "vflip", "pflip", "move", data_xyz=(1.0, 1.5, 1.0),
                viewport_xy=self._viewport_for((1.0, 1.5, 1.0)), button="none",
            ),
        )
        self.assertNotEqual(self.fx.manager.crop_controller.selection.bounds, start)
        self.fx.dispatch(
            "vflip",
            self.fx.pointer_3d("vflip", "pflip", "cancel", data_xyz=(1.0, 1.5, 1.0), button="none"),
        )
        self.assertEqual(self.fx.manager.crop_controller.selection.bounds, start)


class PopupApplyAndPageCleanupTests(unittest.TestCase):
    def setUp(self):
        self.fx = CropFixture(with_shell=True)
        self.addCleanup(self.fx.close)

    def test_toolbar_opens_popup_and_popup_buttons_apply_crop_and_erase(self):
        self.fx.add_map_view("v1", "p1")
        crop_button = self.fx.make_toolbar_widget(CROP_ANCHOR_ID)
        self.addCleanup(crop_button.deleteLater)
        crop_button.click()
        self.assertEqual(self.fx.active_tool("v1").tool_id, CROP_TOOL_ID)
        popup = self.fx.manager.crop_controller.popup
        self.assertTrue(popup.isVisible())
        for edit, value in zip(popup.edits[:4], ("1", "3", "20", "40")):
            edit.setText(value)
        popup.crop_button.click()
        self.assertEqual(len(self.fx.workspace.create_calls), 1)
        call = self.fx.workspace.create_calls[0]
        self.assertEqual(call["params"]["crop_regions"][0]["logical_bounds"], (1, 3, 1, 3))
        self.assertIsNone(self.fx.active_tool("v1"))
        self.assertFalse(popup.isVisible())
        self.assertFalse(crop_button.isChecked())
        # 第二次：从另一页用「置空」按钮执行。
        self.fx.add_map_view("v2", "p2")
        self.fx.workspace.activate_view("v2")
        self.fx.activate_tool("v2", CROP_TOOL_ID)
        self.fx.manager.show_popup_for_view("v2")
        popup.edits[0].setText("2")
        popup.edits[1].setText("4")
        popup.edits[2].setText("20")
        popup.edits[3].setText("30")
        popup.erase_button.click()
        self.assertEqual(len(self.fx.workspace.create_calls), 2)
        self.assertEqual(
            self.fx.workspace.create_calls[-1]["params"]["crop_regions"][0]["operation"], "erase"
        )
        self.assertEqual(self.fx.workspace.create_calls[-1]["title"], "置空 - 源页")

    def test_invalid_popup_edits_never_apply(self):
        self.fx.add_map_view("v1", "p1")
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        popup = self.fx.manager.crop_controller.popup
        self.fx.manager.show_popup_for_view("v1")
        self.fx.manager.crop_controller.set_selection(
            self.fx.manager.crop_controller.selection, notify=False
        )
        popup.edits[0].setText("nan")
        popup.crop_button.click()
        self.assertEqual(self.fx.workspace.create_calls, [])
        self.assertIsNotNone(self.fx.active_tool("v1"))
        self.assertTrue(popup.error_label.text())

    def test_workspace_page_deleted_event_cleans_only_that_page(self):
        self.fx.add_map_view("v1", "p1")
        self.fx.activate_tool("v1", CROP_TOOL_ID)
        draft_p1 = self.fx.manager.crop_controller.selection_for_page("p1")
        self.fx.deactivate_tool("v1", "esc")
        self.fx.add_map_view("v2", "p2", focused=False)
        self.fx.activate_tool("v2", SELECTION_TOOL_ID)
        self.assertTrue(self.fx.manager.selection_controller.entries_for_page("p2"))
        self.fx.activate_tool("v2", CROP_TOOL_ID)
        self.assertTrue(self.fx.layers("v2"))
        # 模拟工作区删除页面的广播。
        self.fx.manager.on_workspace_page_deleted({"page_id": "p2"})
        self.assertIsNone(self.fx.manager.crop_controller.selection_for_page("p2"))
        self.assertEqual(self.fx.manager.selection_controller.entries_for_page("p2"), ())
        self.assertIsNone(self.fx.active_tool("v2"))
        self.assertEqual(self.fx.layers("v2"), [])
        self.assertEqual(self.fx.manager.crop_controller.selection_for_page("p1"), draft_p1)


class PluginLifecycleCleanupTests(unittest.TestCase):
    def test_deactivate_releases_overlays_popups_and_contributions(self):
        fx = CropFixture(with_shell=True)
        self.addCleanup(fx.close)
        fx.add_map_view("v1", "p1")
        fx.activate_tool("v1", CROP_TOOL_ID)
        fx.manager.show_popup_for_view("v1")
        self.assertTrue(fx.manager.crop_controller.popup.isVisible())
        self.assertTrue(fx.layers("v1"))
        fx.plugin_instance.deactivate()
        self.assertIsNone(fx.active_tool("v1"))
        self.assertEqual(fx.layers("v1"), [])
        self.assertFalse(fx.manager.crop_controller.popup.isVisible())
        self.assertEqual(fx.kernel.contributions("ext.canvas_tools"), [])
        self.assertTrue(fx.canvas.health_check())


if __name__ == "__main__":
    unittest.main()
