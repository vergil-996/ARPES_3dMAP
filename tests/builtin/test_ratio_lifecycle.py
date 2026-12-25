"""绘制比例的源级生命周期、非模态入口与原始主页外观同步。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtCore import QCoreApplication, QEvent, QTimer
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.contracts.services import CORE_WORKSPACE
from bandscope.core.axis_interval import AxisInterval
from bandscope.core.drawing_ratio import DrawingRatio
from bandscope.kernel.lifecycle import KernelRuntime
from tests.support.view_recipe import synthetic_npz


class RatioLifecycleTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = KernelRuntime(data_root=self.root, external_plugin_roots=[])
        self.addCleanup(QCoreApplication.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(self.kernel.shutdown)
        boot = self.kernel.boot()
        self.assertTrue(boot.ok, boot.to_dict())
        self.workspace = self.kernel.services.lookup(CORE_WORKSPACE)
        data = self.kernel.active_instance("builtin.data").plugin
        display = self.kernel.active_instance("builtin.display_controls").plugin
        self.data = data.data_service
        self.controls = display.state
        self.ui = data.ui_controller
        self.sid, self.home = self._load("A")

    def _load(self, name):
        path = self.root / f"{name}.npz"
        synthetic_npz(path, seed=ord(name))
        loaded = self.data.load_source(path, auto_open=True)
        self.assertTrue(loaded.ok, loaded)
        home, = self.workspace.list_pages(loaded.source_id)
        return loaded.source_id, home.page_id

    def test_open_inherits_root_style_and_scan_range_even_with_active_copy(self):
        self.controls.set_colormap(self.home, "viridis")
        self.controls.set_colormap_range(self.home, .1, .7)
        self.controls.set_levels(self.home, 3, 47, 89)
        points = [[0., 0.], [.6, .3], [1., .9]]
        self.controls.set_opacity_points(self.home, points)
        self.workspace.update_page_params(self.home, {"frame_index": None, "time_range": [1, 2]})
        duplicate = self.workspace.duplicate_page(self.home)
        self.assertTrue(duplicate.ok, duplicate)
        self.controls.set_colormap(duplicate.page_id, "plasma")
        self.workspace.update_page_params(duplicate.page_id, {"time_range": None, "frame_index": 0})

        source = self.ui.drawing_ratio_source(self.sid)
        self.assertEqual(source.home_page_id, self.home)
        self.assertEqual(source.source_name, "A")
        self.assertTrue(source.has_scan)
        np.testing.assert_array_equal(source.coords["T"], [-1., 0., 2.])
        self.assertIn("T", source.coord_units)
        self.assertEqual(source.scan_interval, (1, 2))
        self.assertEqual(source.display_params["colormap"], "viridis")
        style = source.display_params["display_style"]
        self.assertEqual(tuple(style["levels"]), (3, 47, 89))
        self.assertEqual(tuple(style["colormap_range"]), (.1, .7))
        self.assertEqual(style["opacity"]["points"], points)

    def test_live_style_from_bound_home_only_and_no_time_or_ratio_writeback(self):
        duplicate = self.workspace.duplicate_page(self.home)
        self.assertTrue(duplicate.ok, duplicate)
        dlg = self.ui.open_drawing_ratio_dialog(source_id=self.sid)
        self.assertTrue(dlg.isVisible())
        self.assertFalse(dlg.isModal())
        self.assertIs(self.ui.open_drawing_ratio_dialog(source_id=self.sid), dlg)
        dlg.scan_slider.set_indices(0, 1)
        dlg._set_ratio(DrawingRatio(x=1.6))
        home_view = next(view for view in self.workspace.list_views() if view.page_id == self.home)
        self.assertTrue(self.workspace.close_view(home_view.view_id).ok)
        self.assertTrue(dlg.isVisible())
        with patch.object(dlg, "set_display_style", wraps=dlg.set_display_style) as update:
            sid_b, home_b = self._load("B")
            self.controls.set_colormap(home_b, "cool")
            self.controls.set_colormap(duplicate.page_id, "gray")
            self.workspace.update_page_params(self.home, {"frame_index": 2})
            update.assert_not_called()
            self.controls.set_colormap(self.home, "viridis")
            self.controls.set_levels(self.home, 1, 25, 99, quality="preview")
            self.controls.set_opacity_points(self.home, [[0., 0.], [1., .4]])
            self.assertEqual(update.call_count, 3)
            params = update.call_args.args[0]
            self.assertEqual(params["colormap"], "viridis")
            self.assertEqual(tuple(params["display_style"]["levels"]), (1, 25, 99))
            self.assertEqual(params["display_style"]["opacity"]["points"][-1][-1], .4)
            self.assertEqual(dlg.scan_slider.selected_indices(), (0, 1))
            self.assertEqual(dlg.ratio(), DrawingRatio(x=1.6))
            dlg.reject()
            self.controls.set_colormap(self.home, "plasma")
            self.assertEqual(update.call_count, 3)
        self.assertTrue(self.data.drawing_ratio(self.sid).is_default())
        self.assertTrue(self.data.drawing_ratio(sid_b).is_default())
        self.assertEqual(self.ui.drawing_ratio_source(self.sid).scan_interval, (2, 2))

    def test_source_switch_commit_generation_and_stale_callbacks(self):
        first = self.ui.open_drawing_ratio_dialog(source_id=self.sid)
        sid_b, _ = self._load("B")
        second = self.ui.open_drawing_ratio_dialog(source_id=sid_b)
        self.assertIsNot(second, first)
        first._set_ratio(DrawingRatio(x=2.0))
        first.accept_button.click()
        self.assertEqual(self.data.drawing_ratio(self.sid).x, 2.0)
        self.assertTrue(self.data.drawing_ratio(sid_b).is_default())
        first = self.ui.open_drawing_ratio_dialog(source_id=self.sid)
        self.assertEqual(first.ratio(), DrawingRatio(x=2.0))
        result = self.data.reassign_axes(self.sid, self.data.get_assignment(self.sid))
        self.assertTrue(result.ok, result)
        self.assertFalse(first.isVisible())
        self.assertTrue(second.isVisible())
        fresh = self.ui.open_drawing_ratio_dialog(source_id=self.sid)
        self.assertIsNot(fresh, first)
        before = self.data.drawing_ratio(self.sid)
        first.ratioCommitted.emit(DrawingRatio(x=3.0))
        self.assertEqual(self.data.drawing_ratio(self.sid), before)
        self.assertTrue(self.data.unload_source(self.sid).ok)
        self.assertFalse(fresh.isVisible())
        self.assertTrue(second.isVisible())
        self.ui.close()
        self.assertFalse(second.isVisible())
        second.ratioCommitted.emit(DrawingRatio(y=4.0))
        self.assertTrue(self.data.drawing_ratio(sid_b).is_default())

    def test_rotation_tool_tracks_active_source_when_editing_background_source(self):
        button = QWidget()
        self.addCleanup(button.deleteLater)
        button.setObjectName("display_tool_rotation")
        editor = self.ui.open_drawing_ratio_dialog(source_id=self.sid)
        sid_b, _ = self._load("B")
        self.assertEqual(self.ui.active_source_id(), sid_b)
        editor._set_ratio(DrawingRatio(x=1.25))
        editor.accept_button.click()
        self.assertTrue(button.isEnabled())
        self.assertTrue(self.workspace.switch_source(self.sid).ok)
        self.assertFalse(button.isEnabled())
        self.assertTrue(self.workspace.switch_source(sid_b).ok)
        self.assertTrue(button.isEnabled())

    def test_physical_scan_interval_and_single_frame(self):
        source = self.ui.drawing_ratio_source(self.sid)
        interval = AxisInterval.from_indices(source.coords["T"], 1, 2, axis_key="delay")
        self.workspace.update_page_params(
            self.home, {"time_interval": interval.as_dict(), "frame_index": None},
        )
        self.assertEqual(self.ui.drawing_ratio_source(self.sid).scan_interval, (1, 2))
        self.workspace.update_page_params(self.home, {"frame_index": 1})
        self.assertEqual(self.ui.drawing_ratio_source(self.sid).scan_interval, (1, 1))

    def test_axis_draft_survives_non_modal_ratio_without_early_apply(self):
        # 走用户入口。Qt 回调里只记录结果，所有断言在回到 unittest 后执行。
        seen = {}
        axis = self.ui.build_axis_dialog(self.sid)

        def open_ratio():
            try:
                axis.scan_unit.setText("pending-unit")
                axis.drawing_ratio_button.click()
                seen["hidden"] = not axis.isVisible()
                seen["unblocked"] = self.app.activeModalWidget() is None
                dlg = self.ui.open_drawing_ratio_dialog(source_id=self.sid)
                seen["active"] = dlg.isVisible() and not dlg.isModal()
                dlg.reject()
                seen["restored"] = self.app.activeModalWidget() is axis
                seen["draft"] = axis.scan_unit.text()
            except Exception as error:
                seen["error"] = str(error)
            finally:
                axis.reject()

        QTimer.singleShot(0, open_ratio)
        with patch.object(self.ui, "build_axis_dialog", return_value=axis):
            self.ui.open_axis_dialog(source_id=self.sid)
        self.assertEqual(seen, {
            "hidden": True, "unblocked": True, "active": True, "restored": True,
            "draft": "pending-unit",
        })
        self.assertNotEqual(self.data.get_assignment(self.sid).scan_unit, "pending-unit")

    def test_axis_command_still_returns_accept_receipt(self):
        axis = self.ui.build_axis_dialog(self.sid)
        QTimer.singleShot(0, axis.accept)
        with patch.object(self.ui, "build_axis_dialog", return_value=axis):
            receipt = self.ui.open_axis_dialog(source_id=self.sid)
        self.assertTrue(receipt.ok, receipt)
        self.assertEqual(receipt.source_id, self.sid)

    def test_first_source_applies_while_second_editor_remains_open(self):
        sid_b, _ = self._load("B")
        first = self.ui.build_axis_dialog(self.sid)
        second = self.ui.build_axis_dialog(sid_b)
        self.assertIn("A", first.windowTitle())
        self.assertIn("B", second.windowTitle())
        events = []

        def confirm_first():
            try:
                second.drawing_ratio_button.click()
                self.ui.open_drawing_ratio_dialog(source_id=self.sid).reject()
                first.accept()
                events.append("A 已确认")
            finally:
                self.ui.open_drawing_ratio_dialog(source_id=sid_b).reject()
                second.reject()

        def edit_both():
            first.drawing_ratio_button.click()
            QTimer.singleShot(0, confirm_first)
            self.ui.open_axis_dialog(source_id=sid_b)
            events.append("B 已关闭")

        def apply(_dialog, *, source_id):
            events.append(source_id)
            return source_id

        with patch.object(self.ui, "build_axis_dialog", side_effect=[first, second]), \
                patch.object(self.ui, "apply_axis_dialog", side_effect=apply):
            QTimer.singleShot(0, edit_both)
            result = self.ui.open_axis_dialog(source_id=self.sid)
        self.assertEqual(result, self.sid)
        self.assertEqual(events, [self.sid, "A 已确认", "B 已关闭"])
