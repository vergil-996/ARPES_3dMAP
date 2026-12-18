# -*- coding: utf-8 -*-
"""工具栏置黑/置白与多视图切焦记忆回归（真实 KernelRuntime + ShellWindow + 业务插件）。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QKeyEvent, QMouseEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.crop_selection.model import (
    CROP_ANCHOR_ID,
    CROP_TOOL_ID,
    SELECTION_ANCHOR_ID,
    SELECTION_TOOL_ID,
)
from bandscope.builtin.slicing.common import SLOT_PATH_SLICE, TOOL_PATH_SLICE
from bandscope.contracts.services import CORE_CANVAS, CORE_SHELL, CORE_WORKSPACE
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    page_view,
    process_events,
    show_window,
    synthetic_4d,
    wait_view_snapshot,
)


def _drag_window(widget, dx: int, dy: int, *, local_point: QPoint | None = None) -> None:
    local = local_point if local_point is not None else QPoint(widget.width() // 2, 12)
    start_global = widget.mapToGlobal(local)
    end_global = start_global + QPoint(dx, dy)
    for etype, gpos, btn, btns in (
        (QEvent.MouseButtonPress, start_global, Qt.LeftButton, Qt.LeftButton),
        (QEvent.MouseMove, end_global, Qt.NoButton, Qt.LeftButton),
        (QEvent.MouseButtonRelease, end_global, Qt.LeftButton, Qt.NoButton),
    ):
        QApplication.sendEvent(
            widget,
            QMouseEvent(etype, QPointF(local), QPointF(gpos), btn, btns, Qt.NoModifier),
        )


class ToolbarViewFocusMemoryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-toolbar-focus-")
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
        self._tmp.cleanup()

    def _boot_two_views(self):
        runtime, receipt = boot_flow_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        window = show_window(runtime)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        canvas = runtime.services.lookup(CORE_CANVAS)
        shell = runtime.services.lookup(CORE_SHELL)

        fixture = synthetic_4d(self.tmp_root / "toolbar_focus.npz")
        load_source_via_command(runtime, fixture["path"], display_name="合成 4D")
        home_page = workspace.active_page()
        self.assertIsNotNone(home_page)
        wait_view_snapshot(canvas, home_page.page_id, timeout=15.0, app=self.app)
        view_a = page_view(workspace, home_page.page_id)
        self.assertIsNotNone(view_a)

        slicing = runtime.active_instance("builtin.slicing").plugin.runtime
        slice_receipt = slicing.create_axis_slice((2,), source_page=home_page)[0]
        self.assertTrue(slice_receipt.ok, slice_receipt.message)
        slice_page = workspace.get_page(slice_receipt.page_id)
        wait_view_snapshot(canvas, slice_page.page_id, timeout=15.0, app=self.app)
        view_b = page_view(workspace, slice_page.page_id)
        self.assertIsNotNone(view_b)
        self.assertNotEqual(view_a.view_id, view_b.view_id)

        # 回到视图 A 作为初始聚焦视图。
        self.assertTrue(workspace.activate_view(view_a.view_id).ok)
        process_events(self.app, rounds=4)
        return window, shell, workspace, canvas, view_a.view_id, view_b.view_id, home_page, slice_page

    def _toolbar_widget(self, window, item_id: str):
        host = window.slot_host("canvas.floating_toolbar")
        widgets = host.widgets_for_item(item_id)
        self.assertTrue(widgets, f"未找到悬浮工具栏控件：{item_id}")
        return widgets[0]

    def test_rotation_focus_memory_toggle_and_per_view_draggable_position(self):
        window, _shell, workspace, _canvas, view_a, view_b, _page_a, _page_b = self._boot_two_views()
        rotation = self._toolbar_widget(window, "anchor:tool.rotation")
        btn = rotation.toggle_button
        panel = rotation.panel

        # 初始置白且面板收起。
        self.assertFalse(btn.isChecked())
        self.assertFalse(panel.isVisible())

        # 视图 A 点击 Z 轴旋转：置黑并打开旋转面板；旋转到非零角度并拖动到自定义位置。
        btn.click()
        process_events(self.app, rounds=2)
        self.assertTrue(btn.isChecked())
        self.assertTrue(panel.isVisible())
        rotation.dial.drag_finished.emit(25.0)
        process_events(self.app, rounds=2)
        self.assertAlmostEqual(rotation.current_angle(), 25.0, places=2)

        panel.move(140, 160)
        _drag_window(panel, 90, 45, local_point=panel.title_label.geometry().center())
        pos_a = QPoint(panel.pos())
        self.assertEqual(panel.remembered_position(view_a), pos_a)

        # 切到视图 B：旧面板收起、按钮回到置白；视图 B 角度为 0°。
        self.assertTrue(workspace.activate_view(view_b).ok)
        process_events(self.app, rounds=4)
        self.assertFalse(panel.isVisible())
        self.assertFalse(btn.isChecked())
        self.assertAlmostEqual(rotation.current_angle(), 0.0, places=2)

        # 切回视图 A：按钮保持置黑、旋转面板重新出现且停在拖动记住的位置、角度仍为 25°。
        self.assertTrue(workspace.activate_view(view_a).ok)
        process_events(self.app, rounds=4)
        self.assertTrue(btn.isChecked())
        self.assertTrue(panel.isVisible())
        self.assertEqual(panel.pos(), pos_a)
        self.assertAlmostEqual(rotation.current_angle(), 25.0, places=2)

        # 再次点击 Z 轴旋转按钮：即使当前角度非零（25°），也必须收起面板并回到置白状态。
        btn.click()
        process_events(self.app, rounds=2)
        self.assertFalse(panel.isVisible())
        self.assertFalse(btn.isChecked())

        # 再切到视图 B 并切回视图 A：A 记住的是关闭态，不再自动弹出。
        self.assertTrue(workspace.activate_view(view_b).ok)
        process_events(self.app, rounds=3)
        self.assertTrue(workspace.activate_view(view_a).ok)
        process_events(self.app, rounds=3)
        self.assertFalse(panel.isVisible())
        self.assertFalse(btn.isChecked())

        # 重新打开后按 Esc 同样收起并回到置白。
        btn.click()
        process_events(self.app, rounds=2)
        self.assertTrue(panel.isVisible())
        self.assertTrue(btn.isChecked())
        QApplication.sendEvent(panel, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        process_events(self.app, rounds=2)
        self.assertFalse(panel.isVisible())
        self.assertFalse(btn.isChecked())

    def test_rotation_switch_through_empty_view_does_not_leak_to_other_view(self):
        window, _shell, workspace, _canvas, view_a, view_b, _page_a, _page_b = self._boot_two_views()
        rotation = self._toolbar_widget(window, "anchor:tool.rotation")
        btn = rotation.toggle_button
        panel = rotation.panel

        btn.click()
        process_events(self.app, rounds=2)
        self.assertTrue(panel.isVisible())

        empty = workspace.open_empty_view(activate=True)
        self.assertTrue(empty.ok)
        process_events(self.app, rounds=4)
        self.assertFalse(panel.isVisible())
        self.assertFalse(btn.isChecked())

        # 从空白视图切到未打开旋钮的视图 B：不能把视图 A 的旋钮错误弹到 B 上。
        self.assertTrue(workspace.activate_view(view_b).ok)
        process_events(self.app, rounds=4)
        self.assertFalse(panel.isVisible())
        self.assertFalse(btn.isChecked())

        # 切回视图 A：仍恢复 A 的旋钮与置黑状态。
        self.assertTrue(workspace.activate_view(view_a).ok)
        process_events(self.app, rounds=4)
        self.assertTrue(panel.isVisible())
        self.assertTrue(btn.isChecked())

    def test_crop_and_selection_focus_memory_independent_per_view_and_clean_toggle_off(self):
        window, _shell, workspace, canvas, view_a, view_b, _page_a, _page_b = self._boot_two_views()
        crop_btn = self._toolbar_widget(window, CROP_ANCHOR_ID)
        selection_btn = self._toolbar_widget(window, SELECTION_ANCHOR_ID)
        crop_manager = self.runtime.active_instance("builtin.crop_selection").plugin._manager
        selection_panel = window.floating_selection_panel

        # 视图 A 开启裁剪：置黑、活动工具为裁剪、裁剪浮窗可见并拖动到自定义位置。
        crop_btn.click()
        process_events(self.app, rounds=3)
        self.assertTrue(crop_btn.isChecked())
        self.assertFalse(selection_btn.isChecked())
        self.assertEqual(canvas.active_tool(view_a).tool_id, CROP_TOOL_ID)
        crop_popup = crop_manager.crop_controller.popup
        self.assertTrue(crop_popup.isVisible())
        crop_popup.move(180, 190)
        _drag_window(crop_popup, 60, 40)
        remembered_crop_pos = QPoint(crop_popup.pos())

        # 切到视图 B：裁剪按钮置白、裁剪浮窗收起、B 没有活动工具。
        self.assertTrue(workspace.activate_view(view_b).ok)
        process_events(self.app, rounds=4)
        self.assertFalse(crop_btn.isChecked())
        self.assertFalse(selection_btn.isChecked())
        self.assertFalse(crop_popup.isVisible())
        self.assertIsNone(canvas.active_tool(view_b))

        # 视图 B 开启框选：框选置黑、次栏展开、并呼出框选浮窗。
        selection_btn.click()
        process_events(self.app, rounds=3)
        self.assertTrue(selection_btn.isChecked())
        self.assertFalse(crop_btn.isChecked())
        self.assertEqual(canvas.active_tool(view_b).tool_id, SELECTION_TOOL_ID)
        self.assertTrue(selection_panel._visible_requested)
        self.assertTrue(crop_manager.show_popup_for_view(view_b))
        sel_popup = crop_manager.selection_controller.popup
        self.assertTrue(sel_popup.isVisible())

        # 切回视图 A：A 恢复裁剪置黑 + 裁剪工具 + 裁剪浮窗位置；B 的框选次栏与浮窗收起。
        self.assertTrue(workspace.activate_view(view_a).ok)
        process_events(self.app, rounds=4)
        self.assertTrue(crop_btn.isChecked())
        self.assertFalse(selection_btn.isChecked())
        self.assertEqual(canvas.active_tool(view_a).tool_id, CROP_TOOL_ID)
        self.assertTrue(crop_popup.isVisible())
        self.assertEqual(crop_popup.pos(), remembered_crop_pos)
        self.assertFalse(selection_panel._visible_requested)
        self.assertFalse(sel_popup.isVisible())

        # 视图 A 再次点击裁剪按钮：干净退出并回到置白。
        crop_btn.click()
        process_events(self.app, rounds=3)
        self.assertFalse(crop_btn.isChecked())
        self.assertFalse(crop_popup.isVisible())
        self.assertIsNone(canvas.active_tool(view_a))

        # 切回视图 B：B 仍恢复框选置黑 + 框选工具 + 次栏 + 框选浮窗。
        self.assertTrue(workspace.activate_view(view_b).ok)
        process_events(self.app, rounds=4)
        self.assertTrue(selection_btn.isChecked())
        self.assertFalse(crop_btn.isChecked())
        self.assertEqual(canvas.active_tool(view_b).tool_id, SELECTION_TOOL_ID)
        self.assertTrue(selection_panel._visible_requested)
        self.assertTrue(sel_popup.isVisible())

        # 视图 B 再次点击框选按钮：干净退出并回到置白。
        selection_btn.click()
        process_events(self.app, rounds=3)
        self.assertFalse(selection_btn.isChecked())
        self.assertFalse(selection_panel._visible_requested)
        self.assertFalse(sel_popup.isVisible())
        self.assertIsNone(canvas.active_tool(view_b))

    def test_path_slice_and_flip_focus_memory_across_views(self):
        window, _shell, workspace, canvas, view_a, view_b, _page_a, _page_b = self._boot_two_views()
        path_btn = self._toolbar_widget(window, SLOT_PATH_SLICE)
        flip_btn = self._toolbar_widget(window, "anchor:tool.flip")

        # 视图 A 开启图像翻转，视图 B 保持未翻转并开启折线路径选点。
        flip_btn.click()
        process_events(self.app, rounds=2)
        self.assertTrue(flip_btn.isChecked())

        self.assertTrue(workspace.activate_view(view_b).ok)
        process_events(self.app, rounds=4)
        self.assertFalse(flip_btn.isChecked())
        self.assertFalse(path_btn.isChecked())

        path_btn.click()
        process_events(self.app, rounds=3)
        self.assertTrue(path_btn.isChecked())
        self.assertEqual(canvas.active_tool(view_b).tool_id, TOOL_PATH_SLICE)

        # 切回视图 A：翻转保持置黑、路径按钮置白。
        self.assertTrue(workspace.activate_view(view_a).ok)
        process_events(self.app, rounds=4)
        self.assertTrue(flip_btn.isChecked())
        self.assertFalse(path_btn.isChecked())

        # 切回视图 B：翻转置白、路径选点恢复置黑且工具重新激活，再次点击可退出。
        self.assertTrue(workspace.activate_view(view_b).ok)
        process_events(self.app, rounds=4)
        self.assertFalse(flip_btn.isChecked())
        self.assertTrue(path_btn.isChecked())
        self.assertEqual(canvas.active_tool(view_b).tool_id, TOOL_PATH_SLICE)

        path_btn.click()
        process_events(self.app, rounds=3)
        self.assertFalse(path_btn.isChecked())
        self.assertIsNone(canvas.active_tool(view_b))


if __name__ == "__main__":
    unittest.main()
