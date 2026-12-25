"""单曲线与比较页从悬浮工具栏裁剪到结果页的离屏集成测试。"""
from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QKeyEvent, QMouseEvent
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.crop_selection.model import CROP_ANCHOR_ID, CROP_TOOL_ID, SELECTION_ANCHOR_ID
from bandscope.builtin.crop_selection.entry import COMMAND_APPLY_CROP, COMMAND_APPLY_ERASE, COMMAND_ADD_SELECTION
from bandscope.builtin.denoise.pipeline import PIPELINE_SERVICE_ID
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_EXPORT, CORE_PERSISTENCE, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.interval_binding import INTERVAL_KIND_TIME
from bandscope.processing.denoise_config import GAUSSIAN_1D_METHOD_NAME
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    process_events,
    show_window,
    synthetic_4d,
    wait_until,
)


class CurveCropTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="bandscope-curve-crop-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.runtime, boot = boot_flow_runtime(self.root)
        self.addCleanup(process_events, self.app)
        self.addCleanup(self.runtime.shutdown)
        self.assertTrue(boot.ok, boot.to_dict())
        self.window = show_window(self.runtime)
        self.workspace = self.runtime.services.lookup(CORE_WORKSPACE)
        self.canvas = self.runtime.services.lookup(CORE_CANVAS)

    def _load_source(self):
        fixture = synthetic_4d(
            self.root / "curves.npz", shape=(4, 3, 9, 4), energy=np.arange(4.0, -5.0, -1.0)
        )
        return load_source_via_command(self.runtime, fixture["path"])

    def _active_plot(self):
        process_events(self.app)
        view_id = self.workspace.active_view().view_id
        host = self.canvas._views[view_id].controller.widget()
        plot = host.findChild(BandScopeFigureCanvas)
        self.assertIsNotNone(plot)
        self.assertTrue(wait_until(lambda: bool(plot.figure.axes[0].lines), app=self.app))
        return plot

    def _open_crop(self):
        toolbar = self.window.slot_host("canvas.floating_toolbar")
        self.assertTrue(toolbar.entry_visible(CROP_ANCHOR_ID))
        self.assertFalse(toolbar.entry_visible(SELECTION_ANCHOR_ID))
        button = toolbar.widgets_for_item(CROP_ANCHOR_ID)[0]
        self.assertTrue(button.isEnabled())
        button.click()
        process_events(self.app)
        view = self.workspace.active_view()
        active = self.canvas.active_tool(view.view_id)
        self.assertIsNotNone(active)
        self.assertEqual(active.tool_id, CROP_TOOL_ID)
        popup = active.manager.crop_controller.popup
        self.assertTrue(popup.isVisible())
        self.assertEqual(sum(edit.isVisible() and edit.isEnabled() for edit in popup.edits), 2)
        self.assertFalse(popup.erase_button.isVisible())
        return popup

    @staticmethod
    def _set_bounds(popup, low, high):
        popup.edits[0].setText(str(low))
        popup.edits[1].setText(str(high))
        popup.edits[1].editingFinished.emit()

    def _apply_crop(self, popup):
        parent = self.workspace.active_page()
        view_id = self.workspace.active_view().view_id
        popup.crop_button.click()
        process_events(self.app)
        child = self.workspace.active_page()
        self.assertEqual(child.parent_page_id, parent.page_id, popup.error_label.text())
        self.assertEqual(child.page_kind, parent.page_kind)
        self.assertFalse(popup.isVisible())
        self.assertIsNone(self.canvas.active_tool(view_id))
        return child

    def _drag(self, plot, start, end, y):
        view_id = self.workspace.active_view().view_id
        process_events(self.app)
        # 通过当前画布映射发送真实拖动，避免依赖窗口尺寸和屏幕缩放倍率。
        for phase, x, button, buttons in (
            (QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton),
            (QEvent.MouseMove, end, Qt.NoButton, Qt.LeftButton),
            (QEvent.MouseButtonRelease, end, Qt.LeftButton, Qt.NoButton),
        ):
            xy = self.canvas.map_2d_data_to_viewport(view_id, x, y)
            self.assertIsNotNone(xy)
            event = QMouseEvent(phase, QPointF(*xy), button, buttons, Qt.NoModifier)
            QApplication.sendEvent(plot, event)
        process_events(self.app)

    def test_curve_crop_command_rejects_rectangles_erase_and_numbered_boxes(self):
        result = self.workspace.create_page(
            "builtin:generic_curve", open_view=True, activate=True,
            params={"base_curve": {"x_data": [0, 1, 2, 3], "y_data": [1, 900, -1, 2]}},
        )
        self.assertTrue(result.ok, result.message)
        self._active_plot()
        shell = self.runtime.services.lookup(CORE_SHELL)
        for command, bounds in (
            (COMMAND_APPLY_CROP, [1, 2, -5, 5]), (COMMAND_APPLY_ERASE, [1, 2]),
            (COMMAND_ADD_SELECTION, [1, 2, -5, 5]), (COMMAND_APPLY_CROP, [1, 1]),
        ):
            receipt = shell.execute_command(command, bounds=bounds)
            self.assertFalse(receipt.result["ok"], receipt)
            self.assertEqual(self.workspace.active_page().page_id, result.page_id)
        receipt = shell.execute_command(COMMAND_APPLY_CROP, bounds=[1, 2])
        self.assertTrue(receipt.result["ok"], receipt)
        line = self._active_plot().figure.axes[0].lines[0]
        np.testing.assert_array_equal(line.get_ydata(), [900, -1])

    def test_sourceless_curve_drag_empty_interval_and_escape(self):
        result = self.workspace.create_page(
            "builtin:generic_curve",
            params={"base_curve": {"x_data": list(range(11)), "y_data": list(range(10, 21))}},
            open_view=True, activate=True,
        )
        self.assertTrue(result.ok, result.message)
        plot = self._active_plot()
        popup = self._open_crop()
        self._set_bounds(popup, 2, 8)
        self._drag(plot, 2, 4, y=15)
        low, high = popup.read_bounds(2)
        self.assertEqual(round(low), 4)
        self.assertEqual(high, 8)

        self._set_bounds(popup, 2.25, 2.75)
        popup.crop_button.click()
        process_events(self.app)
        self.assertTrue(popup.error_label.isVisible())
        self.assertEqual(self.workspace.active_page().page_id, result.page_id)
        QApplication.sendEvent(plot, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        process_events(self.app)
        self.assertFalse(popup.isVisible())
        self.assertIsNone(self.canvas.active_tool(result.view_id))
        self.assertEqual(len(self.workspace.list_pages()), 1)
        self.assertEqual(len(plot.figure.axes[0].lines), 1)

    def test_flipped_comparison_uses_one_physical_interval_on_independent_grids(self):
        source = self._load_source()
        result = self.workspace.create_page(
            "builtin:curve_comparison_1d", source_id=source, open_view=True, activate=True,
            params={
                "comparison_kind": "builtin:edc_curve", "x_match_policy": "per_curve", "e_flipped": True,
                "base_curve": {
                    "curve_id": "a", "x_axis_key": "E",
                    "x_data": [6, 4, 2, 1, -1], "y_data": [5, 3, 8, 1000, 9],
                },
                "overlay_curves": [{
                    "curve_id": "b", "x_axis_key": "E",
                    "x_data": [5, 3.5, 1.5, -0.5], "y_data": [8, 7, 6, 5],
                }],
            },
        )
        self.assertTrue(result.ok, result.message)
        plot = self._active_plot()
        original = plot.figure.axes[0]
        self.assertEqual(len(original.lines), 2)
        popup = self._open_crop()
        self._set_bounds(popup, -1, 4)
        # 共有镜像中心为 2.5。拖动画面左线会改动物理上限，右线不动。
        np.testing.assert_allclose([line.get_xdata() for line in original.lines[2:]], [[1, 1], [6, 6]])
        self._drag(plot, 1, 2.75, y=500)
        low, high = popup.read_bounds(2)
        self.assertEqual(low, -1)
        self.assertTrue(2 < high < 2.5)
        child = self._apply_crop(popup)
        curves = self.runtime.services.lookup("builtin.spectral_analysis.curve_pages")
        axes = curves.read_curve_axes(child.page_id)
        self.assertTrue(axes["ok"], axes)
        self.assertTrue(axes["e_flipped"])
        self.assertEqual(len(axes["curves"]), 2)
        np.testing.assert_array_equal(axes["curves"][0]["x_data"], [2, 1, -1])
        np.testing.assert_array_equal(axes["curves"][1]["x_data"], [1.5, -0.5])
        first, second = self._active_plot().figure.axes[0].lines
        np.testing.assert_array_equal(first.get_ydata(), [8, 1000, 9])
        np.testing.assert_array_equal(second.get_ydata(), [6, 5])
        np.testing.assert_array_equal(original.lines[0].get_ydata(), [5, 3, 8, 1000, 9])

    def test_zoomed_crop_reopens_in_view_and_zero_x_point_stays_visible(self):
        result = self.workspace.create_page(
            "builtin:generic_curve", open_view=True, activate=True,
            params={"base_curve": {"x_data": list(range(-10, 11)), "y_data": list(range(21))}},
        )
        self.assertTrue(result.ok, result.message)
        plot = self._active_plot()
        popup = self._open_crop()
        self._set_bounds(popup, -8, 8)
        QApplication.sendEvent(popup.edits[0], QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        process_events(self.app)
        self.assertIsNone(self.canvas.active_tool(result.view_id))
        self.assertTrue(self.canvas.set_curve_zoom_ratio(result.view_id, 5, 2))
        popup = self._open_crop()
        left, right = plot.figure.axes[0].get_xlim()
        low, high = popup.read_bounds(2)
        self.assertTrue(left < low < high < right)
        self._drag(plot, low + 0.005, low + 0.005, y=10)
        self.assertEqual(popup.read_bounds(2), (low, high))
        self._set_bounds(popup, -0.1, 0.1)
        self._apply_crop(popup)
        axes = self._active_plot().figure.axes[0]
        np.testing.assert_array_equal(axes.lines[0].get_xdata(), [0])
        self.assertEqual(axes.lines[0].get_marker(), "o")
        popup = self._open_crop()
        low, high = popup.read_bounds(2)
        left, right = axes.get_xlim()
        self.assertGreater(high - low, (right - left) / 2)

    def test_repeated_crop_restores_locked_denoise_on_first_draw_after_two_roundtrips(self):
        source = self._load_source()
        result = self.workspace.create_page(
            "builtin:generic_curve", source_id=source, open_view=True, activate=True,
            params={"base_curve": {"x_data": list(range(9)), "y_data": [0, 0, 10, 0, 0, 0, 8, 0, 0]}},
        )
        self.assertTrue(result.ok, result.message)
        original = self._active_plot().figure.axes[0]
        pipeline = self.runtime.services.lookup(PIPELINE_SERVICE_ID)
        pipeline.set_pipeline(
            [{"id": "smooth", "label": GAUSSIAN_1D_METHOD_NAME, "params": {"sigma": 1}}],
            page_id=result.page_id,
        )
        self.assertTrue(pipeline.apply_async(page_id=result.page_id)["ok"])
        self.assertTrue(wait_until(lambda: original.lines[0].get_ydata()[3] > 0, app=self.app))
        expected = original.lines[0].get_ydata()[3:6].copy()
        for interval in [(1, 7), (3, 5)]:
            popup = self._open_crop()
            self._set_bounds(popup, *interval)
            self._apply_crop(popup)
        np.testing.assert_allclose(self._active_plot().figure.axes[0].lines[0].get_ydata(), expected)
        persistence = self.runtime.services.lookup(CORE_PERSISTENCE)
        for i in range(2):
            path = self.root / f"curve-{i}.bsview.json"
            saved = persistence.save_recipe(str(path))
            self.assertTrue(saved.ok, saved.message)
            loaded = persistence.load_recipe(str(path))
            self.assertTrue(loaded.ok, loaded.message)
            page = self.workspace.active_page()
            steps = page.provenance["params"]["curve_x_crops"]
            parent = self.workspace.get_page(page.parent_page_id)
            self.assertEqual([s["source_page_id"] for s in steps], [parent.parent_page_id, parent.page_id])
            line = self._active_plot().figure.axes[0].lines[0]
            np.testing.assert_array_equal(line.get_xdata(), [3, 4, 5])
            np.testing.assert_allclose(line.get_ydata(), expected)

    def test_denoised_energy_dos_keeps_edges_export_and_time_binding(self):
        source = self._load_source()
        spectral = self.runtime.active_instance("builtin.spectral_analysis").plugin
        home = self.workspace.active_page()
        result = spectral.runtime.create_energy_dos(home.page_id, open_view=True, activate=True)
        self.assertTrue(result.ok, result.message)
        original = self._active_plot().figure.axes[0]
        raw = original.lines[0].get_ydata().copy()
        pipeline = self.runtime.services.lookup(PIPELINE_SERVICE_ID)
        pipeline.set_pipeline(
            [{"id": "smooth", "label": GAUSSIAN_1D_METHOD_NAME, "params": {"sigma": 1.5}}],
            page_id=result.page_id,
        )
        applied = pipeline.apply_async(page_id=result.page_id)
        self.assertTrue(applied["ok"], applied)
        self.assertTrue(wait_until(
            lambda: not np.allclose(original.lines[0].get_ydata(), raw), app=self.app
        ))
        smoothed = original.lines[0].get_ydata().copy()
        self.assertFalse(np.allclose(smoothed[2:7], raw[2:7]))
        popup = self._open_crop()
        self._set_bounds(popup, -2, 2)
        child = self._apply_crop(popup)
        cropped = self._active_plot().figure.axes[0]
        np.testing.assert_array_equal(cropped.lines[0].get_xdata(), [2, 1, 0, -1, -2])
        np.testing.assert_array_equal(cropped.lines[0].get_ydata(), smoothed[2:7])
        exporter = self.runtime.services.lookup(CORE_EXPORT)
        publication = exporter.capture_publication_snapshot(child.page_id)
        # 出版图按横轴升序存放点对，此例采集轴为降序。
        np.testing.assert_array_equal(publication.payload["curve"]["x"], [-2, -1, 0, 1, 2])
        np.testing.assert_allclose(publication.payload["curve"]["y"], smoothed[2:7][::-1])
        csv = self.root / "cropped.csv"
        exported = exporter.export_page(child.page_id, "csv", str(csv))
        self.assertTrue(exported.ok, exported.message)
        x, y = np.loadtxt(csv, delimiter=",", skiprows=1, unpack=True)
        np.testing.assert_array_equal(x, [2, 1, 0, -1, -2])
        np.testing.assert_allclose(y, smoothed[2:7])

        # 用同一时间点的完整去噪曲线作对照，能检测裁剪后重新滤波导致的边缘偏差。
        provider = spectral.provider(child.page_kind)
        axes = self.runtime.services.lookup(CORE_DATA).list_axes(source)
        binding = provider.interval_binding(child, axes, kind=INTERVAL_KIND_TIME)
        self.assertTrue(binding.editable)
        params = binding.write(binding.space.as_interval(low=60, up=60, locked=True))
        for page_id, plot, previous in (
            (child.page_id, cropped, smoothed[2:7]),
            (result.page_id, original, smoothed),
        ):
            updated = self.workspace.update_page_params(page_id, params, recompute=True)
            self.assertTrue(updated.ok, updated.message)
            self.assertTrue(wait_until(
                lambda: not np.allclose(plot.lines[0].get_ydata(), previous), app=self.app
            ))
            if page_id == child.page_id:
                np.testing.assert_array_equal(original.lines[0].get_ydata(), smoothed)
        np.testing.assert_array_equal(cropped.lines[0].get_xdata(), [2, 1, 0, -1, -2])
        np.testing.assert_array_equal(cropped.lines[0].get_ydata(), original.lines[0].get_ydata()[2:7])
