# -*- coding: utf-8 -*-
"""阶段 4 数据侧回归：候选单位、滑块设置归属、原地改轴换算/清理、新源打开与绘制比例刷新。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication, QDialog, QPushButton

from bandscope.builtin.data.widgets import OpenDataButton
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_SHELL, CORE_WORKSPACE
from bandscope.core.crop_model import CropSelection
from bandscope.core.drawing_ratio import DrawingRatio, rotation_allowed
from bandscope.kernel.lifecycle import KernelRuntime
from tests.builtin.test_display_controls_support import (
    boot_wave2_runtime,
    ensure_app,
    process_events,
    write_synthetic_4d,
)


class _Cancel:
    cancelled = False

    def cancel(self):
        return None

    def raise_if_cancelled(self):
        return None


def _selection_bounds(fixture, ranges) -> tuple:
    bounds = []
    for key, (low, high) in zip(("kx", "ky", "E"), ranges):
        values = np.asarray(fixture[key], dtype=np.float64)
        bounds.extend(sorted((float(values[int(low)]), float(values[int(high)]))))
    return tuple(bounds)


class DataPhase4Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-data-phase4-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None
        self.window = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def boot(self):
        runtime, receipt = boot_wave2_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        self.window = self.shell._ensure_window_raw()
        self.window.resize(1280, 800)
        self.window.show()
        process_events(self.app)
        return runtime

    def boot_full(self):
        data_root = self.tmp_root / "data"
        settings = data_root / "settings"
        settings.mkdir(parents=True, exist_ok=True)
        (settings / "builtin.data.json").write_text(
            json.dumps({"derived_root": str(self.tmp_root / "derived")}), encoding="utf-8"
        )
        runtime = KernelRuntime(data_root=data_root)
        receipt = runtime.boot()
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.shell = runtime.services.lookup(CORE_SHELL)
        self.workspace = runtime.services.lookup(CORE_WORKSPACE)
        self.data = runtime.services.lookup(CORE_DATA)
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        return runtime

    def controller(self):
        host = self.window.slot_host("top_toolbar.left")
        cell = host.anchor_cell("anchor:tb.open_data")
        button = cell.findChildren(OpenDataButton)[0]
        return button._controller

    def open_fixture(self, controller=None, name="synthetic_4d.npz"):
        fixture = write_synthetic_4d(self.tmp_root / name, shape=(4, 3, 5, 4))
        controller = controller or self.controller()
        receipt = controller.load_source_via_command(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(receipt.ok, receipt.message)
        process_events(self.app)
        return fixture, receipt.source_id

    def active_page(self, source_id):
        pages = list(self.workspace.list_pages(source_id))
        self.assertTrue(pages)
        for page in pages:
            if page.page_kind == "builtin:home":
                return page
        return pages[0]

    def ensure_view(self, source_id):
        page = self.active_page(source_id)
        views = [view for view in self.workspace.list_views() if str(view.source_id) == str(source_id) and view.page_id]
        if views:
            return str(views[0].view_id), page
        receipt = self.workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 0},
            title="主页", open_view=True, activate=True,
        )
        self.assertTrue(receipt.ok, receipt.message)
        process_events(self.app)
        views = [view for view in self.workspace.list_views() if str(view.source_id) == str(source_id) and view.page_id]
        self.assertTrue(views)
        page = self.workspace.get_page(receipt.page_id) or page
        return str(views[0].view_id), page

    # ------------------------------------------------------------------ G2-010 候选单位与恢复自动分配
    def test_axis_dialog_units_survive_coordinate_key_change_and_restore(self):
        self.boot()
        controller = self.controller()
        fixture, source_id = self.open_fixture(controller)
        pages_before = [page.page_id for page in self.workspace.list_pages(source_id)]
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            self.assertEqual(dialog._candidate_units["X"]["kx"], "Å⁻¹")
            self.assertIn("kx", dialog._automatic_candidates)
            self.assertIn("ky", dialog._automatic_candidates)
            self.assertEqual(dialog._automatic_candidate_units["X"]["kx"], "Å⁻¹")
            combo = dialog._rows["X"]["coordinate"]
            index_pos = combo.findData("")
            kx_pos = combo.findData("kx")
            self.assertGreaterEqual(index_pos, 0)
            self.assertGreaterEqual(kx_pos, 0)
            combo.setCurrentIndex(index_pos)
            self.assertIsNone(dialog.assignment().coord_units["X"])
            combo.setCurrentIndex(kx_pos)
            self.assertEqual(dialog.assignment().coord_units["X"], "Å⁻¹")
            # 改为索引并应用：原地改轴，源与页面不变
            combo.setCurrentIndex(index_pos)
            receipt = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertTrue(receipt.ok, receipt.message)
        finally:
            dialog.deleteLater()
            process_events(self.app)
        self.assertEqual(len(list(self.data.list_sources())), 1)
        self.assertEqual([page.page_id for page in self.workspace.list_pages(source_id)], pages_before)
        assignment = self.data.get_assignment(source_id)
        self.assertIsNone(assignment.coord_keys["X"])
        axes = {axis.role: axis for axis in self.data.list_axes(source_id)}
        np.testing.assert_allclose(axes["X"].values, np.arange(4, dtype=float))
        # 重新打开：恢复自动分配回到原始文件候选与单位
        reopened = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(reopened)
        try:
            self.assertIn("kx", reopened._automatic_candidates)
            self.assertEqual(reopened._automatic_candidate_units["X"]["kx"], "Å⁻¹")
            reopened.restore_automatic()
            self.assertTrue(reopened.restore_original_requested())
            restored = reopened.assignment()
            self.assertEqual(restored.axis_roles, self.data.auto_assignment(source_id).axis_roles)
            self.assertEqual(restored.coord_keys["X"], "kx")
            self.assertEqual(restored.coord_units["X"], "Å⁻¹")
            receipt = controller.apply_axis_dialog(reopened, source_id=source_id)
            self.assertTrue(receipt.ok, receipt.message)
        finally:
            reopened.deleteLater()
            process_events(self.app)
        axes = {axis.role: axis for axis in self.data.list_axes(source_id)}
        np.testing.assert_allclose(axes["X"].values, fixture["kx"])
        self.assertEqual(axes["X"].unit, "Å⁻¹")
        self.assertEqual(len(list(self.data.list_sources())), 1)
        self.assertEqual([page.page_id for page in self.workspace.list_pages(source_id)], pages_before)

    # ------------------------------------------------------------------ G2-011 滑块停靠按源保存并作用时间轴
    def test_fourth_axis_drag_belongs_to_source_and_applies_to_timeline(self):
        self.boot()
        controller = self.controller()
        _fixture, source_id = self.open_fixture(controller)
        self.ensure_view(source_id)
        process_events(self.app)
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            before = self.data.get_assignment(source_id)
            dialog.pan_combo.setCurrentIndex(dialog.pan_combo.findData("frames"))
            dialog.docking_combo.setCurrentIndex(
                dialog.docking_combo.findData("continuous")
            )
            self.assertFalse(dialog.assignment_changed())
            receipt = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertTrue(receipt.ok, receipt.message)
            self.assertIn("滑块", receipt.message)
        finally:
            dialog.deleteLater()
            process_events(self.app)
        after = self.data.get_assignment(source_id)
        self.assertEqual(after.axis_roles, before.axis_roles)
        self.assertEqual(after.coord_keys, before.coord_keys)
        stored = self.data.fourth_axis_drag(source_id)
        self.assertEqual(stored.continuous_pan, "frames")
        self.assertEqual(stored.docking, "continuous")
        self.assertEqual(len(list(self.data.list_sources())), 1)
        # 持久化到插件设置（重载后回显依据）
        store = self.runtime.active_instance("builtin.data").context.settings_store()
        persisted = store.get("fourth_axis_drag")
        self.assertEqual(persisted[source_id]["continuous_pan"], "frames")
        # 作用于时间轴控制器
        state = self.runtime.services.lookup("builtin.display_controls.state")
        self.assertIsNotNone(state)
        bars = list(state.registered_bars("time") or ())
        self.assertTrue(bars)
        for bar in bars:
            controller_obj = getattr(bar, "time_controller", None)
            self.assertIsNotNone(controller_obj)
            self.assertEqual(controller_obj._fourth_axis_drag.continuous_pan, "frames")
        # 再次打开回显
        reopened = controller.build_axis_dialog(source_id)
        try:
            self.assertEqual(reopened.fourth_axis_drag().continuous_pan, "frames")
            self.assertEqual(reopened.fourth_axis_drag().docking, "continuous")
        finally:
            reopened.deleteLater()
            process_events(self.app)
        # 第二源独立默认值；切回第一源时间轴恢复第一源设置
        _fixture2, second_id = self.open_fixture(controller, "second.npz")
        process_events(self.app)
        second_dialog = controller.build_axis_dialog(second_id)
        try:
            self.assertEqual(second_dialog.fourth_axis_drag().continuous_pan, "physical")
        finally:
            second_dialog.deleteLater()
            process_events(self.app)
        controller.switch_source(source_id)
        process_events(self.app)
        for bar in list(state.registered_bars("time") or ()):
            self.assertEqual(bar.time_controller._fourth_axis_drag.continuous_pan, "frames")

    # ------------------------------------------------------------------ G2-012 原地改轴换算 / 清理与提示
    def test_axis_reassign_inplace_remaps_and_clears_geometry_with_notice(self):
        self.boot_full()
        fixture = write_synthetic_4d(self.tmp_root / "synthetic_4d.npz", shape=(4, 3, 5, 4))
        loaded = self.data.load_source(str(fixture["path"]), display_name="合成 4D")
        self.assertTrue(loaded.ok, loaded.message)
        source_id = loaded.source_id
        kx, ky, energy = fixture["kx"], fixture["ky"], fixture["E"]
        params = {
            "frame_index": 0,
            "axis_interval": {
                "axis_key": "X",
                "minimum": float(kx[0]),
                "maximum": float(kx[3]),
                "low": float(kx[1]),
                "up": float(kx[2]),
                "locked": True,
            },
            "axis_domain": {"minimum": float(kx[0]), "maximum": float(kx[2])},
            "crop_regions": [
                {
                    "view": "3d",
                    "axes": ["X", "Y", "E"],
                    "bounds": [
                        float(kx[0]), float(kx[2]),
                        float(ky[0]), float(ky[2]),
                        float(energy[0]), float(energy[3]),
                    ],
                }
            ],
        }
        page_receipt = self.workspace.create_page(
            "builtin:home", source_id=source_id, params=params, title="主页",
            open_view=False, activate=True,
        )
        self.assertTrue(page_receipt.ok, page_receipt.message)
        page = self.workspace.get_page(page_receipt.page_id)
        sel_receipt = self.workspace.create_page(
            "builtin:home", source_id=source_id, params={"frame_index": 0},
            title="选区页", open_view=True, activate=True,
        )
        self.assertTrue(sel_receipt.ok, sel_receipt.message)
        sel_page_id = str(sel_receipt.page_id)
        sel_view_id = str(sel_receipt.view_id)
        selection = CropSelection(
            "3d", ("X", "Y", "E"), _selection_bounds(fixture, ((0, 2), (0, 2), (1, 3)))
        )
        draft = CropSelection(
            "3d", ("X", "Y", "E"), _selection_bounds(fixture, ((1, 3), (0, 2), (0, 4)))
        )
        added = self.shell.execute_command(
            "builtin.crop_selection:add_selection", view_id=sel_view_id
        )
        self.assertTrue(added.ok, added.message)
        self.assertTrue(added.result.get("ok"), added.result)
        selection_id = int(added.result["selection_id"])
        crop_manager = self.runtime.active_instance("builtin.crop_selection").plugin._manager
        self.assertTrue(
            crop_manager.selection_controller.update_selection(selection_id, selection)
        )
        crop_controller = crop_manager.crop_controller
        crop_controller.page_id = sel_page_id
        crop_controller.set_selection(draft)
        pages_before = [item.page_id for item in self.workspace.list_pages(source_id)]
        # 1) 同维改坐标键 X -> 索引：物理范围等价换算
        layout = self.data.get_assignment(source_id)
        layout.coord_keys["X"] = None
        layout.coord_units["X"] = None
        receipt = self.data.reassign_axes(source_id, layout)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertIn("换算", receipt.message)
        self.assertNotIn("清除", receipt.message)
        params_after = self.workspace.get_page(page.page_id).provenance["params"]
        interval = params_after["axis_interval"]
        self.assertEqual(interval["axis_key"], "X")
        self.assertAlmostEqual(interval["minimum"], 0.0, places=9)
        self.assertAlmostEqual(interval["maximum"], 3.0, places=9)
        self.assertAlmostEqual(interval["low"], 1.0, places=9)
        self.assertAlmostEqual(interval["up"], 2.0, places=9)
        self.assertTrue(interval["locked"])
        np.testing.assert_allclose(params_after["axis_domain"]["minimum"], 0.0, atol=1e-9)
        np.testing.assert_allclose(params_after["axis_domain"]["maximum"], 2.0, atol=1e-9)
        region_bounds = params_after["crop_regions"][0]["bounds"]
        np.testing.assert_allclose(region_bounds[:2], [0.0, 2.0], atol=1e-9)
        np.testing.assert_allclose(region_bounds[2:4], [float(ky[0]), float(ky[2])], atol=0)
        np.testing.assert_allclose(region_bounds[4:], [float(energy[0]), float(energy[3])], atol=0)
        # 真实框选条目经公开命令读回：X 物理范围换算为索引坐标
        listed = self.shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=sel_view_id
        )
        self.assertTrue(listed.ok, listed.message)
        entries = list(listed.result.get("entries") or ())
        self.assertEqual(len(entries), 1)
        np.testing.assert_allclose(
            entries[0]["selection"]["bounds"],
            [0.0, 2.0, float(ky[0]), float(ky[2]), float(energy[3]), float(energy[1])],
            rtol=0, atol=1e-9,
        )
        self.assertFalse(np.allclose(entries[0]["selection"]["bounds"], selection.bounds))
        draft_after = crop_controller.selection_for_page(sel_page_id)
        self.assertIsNotNone(draft_after)
        np.testing.assert_allclose(
            draft_after.bounds,
            [1.0, 3.0, float(ky[0]), float(ky[2]), float(energy[4]), float(energy[0])],
            rtol=0, atol=1e-9,
        )
        self.assertEqual(len(list(self.data.list_sources())), 1)
        self.assertEqual([item.page_id for item in self.workspace.list_pages(source_id)], pages_before)
        # 切片内强度积分必须使用重映射后的选区边界
        spec_plugin = self.runtime.active_instance("builtin.spectral_analysis").plugin
        slice_receipt = spec_plugin.runtime.create_slice_dos(
            sel_page_id, open_view=False, activate=False
        )
        self.assertTrue(slice_receipt.ok, slice_receipt.message)
        slice_page = self.workspace.get_page(slice_receipt.page_id)
        provider = spec_plugin.provider("builtin:slice_dos")
        snapshot = provider.compute_render_model(slice_page, self.data, _Cancel())
        expected = np.array(
            [
                fixture["data"][0:3, 0:3, 1:4, frame].sum(dtype=np.float64)
                for frame in range(fixture["data"].shape[3])
            ],
            dtype=np.float64,
        )
        np.testing.assert_allclose(snapshot.array, expected, atol=1e-4, rtol=0)
        self.assertEqual(len(list(self.data.list_sources())), 1)
        pages_before_swap = [item.page_id for item in self.workspace.list_pages(source_id)]
        self.assertIn(slice_page.page_id, pages_before_swap)
        # 2) 维度互换：无法换算，清理旧参数与实时框选并提示
        swap = self.data.get_assignment(source_id)
        swap.axis_roles["X"], swap.axis_roles["Y"] = swap.axis_roles["Y"], swap.axis_roles["X"]
        swap.coord_keys["X"], swap.coord_keys["Y"] = swap.coord_keys["Y"], swap.coord_keys["X"]
        swap.coord_units["X"], swap.coord_units["Y"] = swap.coord_units["Y"], swap.coord_units["X"]
        receipt = self.data.reassign_axes(source_id, swap)
        self.assertTrue(receipt.ok, receipt.message)
        self.assertIn("清除", receipt.message)
        self.assertIn("轴分配", receipt.message)
        cleared = self.workspace.get_page(page.page_id).provenance["params"]
        self.assertIsNone(cleared.get("axis_interval"))
        self.assertIsNone(cleared.get("axis_domain"))
        self.assertEqual(list(cleared.get("crop_regions") or []), [])
        listed_after = self.shell.execute_command(
            "builtin.crop_selection:list_selections", view_id=sel_view_id
        )
        self.assertTrue(listed_after.ok, listed_after.message)
        self.assertEqual(list(listed_after.result.get("entries") or []), [])
        self.assertIsNone(listed_after.result.get("active_id"))
        self.assertIsNone(crop_controller.selection_for_page(sel_page_id))
        self.assertEqual(len(list(self.data.list_sources())), 1)
        self.assertEqual([item.page_id for item in self.workspace.list_pages(source_id)], pages_before_swap)
        raw = self.data.capture_view_data(scope="source_raw", include_source_transforms=False)
        np.testing.assert_array_equal(raw.array, np.transpose(fixture["data"], (1, 0, 2, 3)))

    # ------------------------------------------------------------------ G2-013 作为新数据源打开
    def test_axis_dialog_new_source_registers_workspace_activates_and_creates_home(self):
        self.boot()
        controller = self.controller()
        _fixture, source_id = self.open_fixture(controller)
        root = self.active_page(source_id)
        child = self.workspace.create_page(
            "builtin:home",
            source_id=source_id,
            parent_page_id=root.page_id,
            title="派生分析",
            open_view=False,
        )
        self.assertTrue(child.ok, child.message)
        old_pages = [page.page_id for page in self.workspace.list_pages(source_id)]
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            self.assertTrue(dialog.is_new_source_target())
            dialog.scan_kind.setCurrentIndex(dialog.scan_kind.findData("temperature"))
            receipt = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertTrue(receipt.ok, receipt.message)
            new_source_id = str(receipt.source_id)
            self.assertNotEqual(new_source_id, source_id)
            sources = {str(record.source_id): record for record in self.workspace.list_sources()}
            self.assertEqual(len(sources), 2)
            self.assertIn(new_source_id, sources)
            self.assertEqual(str(self.workspace.active_source_id()), new_source_id)
            self.assertTrue(sources[new_source_id].is_active)
            new_pages = list(self.workspace.list_pages(new_source_id))
            self.assertTrue(any(page.page_kind == "builtin:home" for page in new_pages))
            active_page = self.workspace.active_page()
            self.assertIsNotNone(active_page)
            self.assertEqual(str(active_page.source_id), new_source_id)
            self.assertEqual(
                [page.page_id for page in self.workspace.list_pages(source_id)], old_pages
            )
            self.assertEqual(self.data.get_assignment(source_id).scan_kind, "time")
            self.assertEqual(self.data.get_assignment(new_source_id).scan_kind, "temperature")
            self.assertEqual(len(list(self.data.list_sources())), 2)
        finally:
            dialog.deleteLater()
            process_events(self.app)

    # ------------------------------------------------------------------ G2-024 绘制比例刷新 / 3D 取景 / 旋转禁用
    def test_drawing_ratio_commit_reset_refreshes_views_without_resetting_camera(self):
        self.boot()
        controller = self.controller()
        _fixture, source_id = self.open_fixture(controller)
        view_id, _page = self.ensure_view(source_id)
        process_events(self.app)

        class _FakeCanvas:
            def __init__(self, views):
                self.views = list(views)
                self.refreshes = []
                self.resets = []

            def attached_views(self):
                return tuple(self.views)

            def request_refresh(self, view_id, **kwargs):
                self.refreshes.append((str(view_id), dict(kwargs)))

            def refresh_view(self, view_id):
                self.refreshes.append((str(view_id), {"cause": "refresh_view"}))

            def reset_view_camera(self, view_id):
                self.resets.append(str(view_id))

        fake = _FakeCanvas([view_id])
        original_provider = controller._canvas_provider
        controller._canvas_provider = lambda: fake
        try:
            receipt = controller.apply_drawing_ratio(
                source_id, DrawingRatio(x=2.0, y=1.0, e=1.0)
            )
            self.assertTrue(receipt.ok, receipt.message)
            # v1.28.0 在新网格生效后按对角线调整相机，不能在刷新前丢掉用户视角。
            self.assertEqual(fake.resets, [])
            self.assertEqual(len(fake.refreshes), 1)
            refresh_view, refresh_kwargs = fake.refreshes[0]
            self.assertEqual(refresh_view, view_id)
            self.assertEqual(refresh_kwargs.get("cause"), "drawing_ratio")
            self.assertEqual(refresh_kwargs.get("quality"), "exact")
            self.assertEqual(refresh_kwargs.get("source_id"), source_id)
            self.assertAlmostEqual(self.data.drawing_ratio(source_id).x, 2.0)
            self.assertFalse(
                rotation_allowed(
                    {"X": "Å⁻¹", "Y": "Å⁻¹"},
                    DrawingRatio(x=2.0, y=1.0, e=1.0),
                )
            )
            widgets = [
                widget for widget in self.app.allWidgets()
                if widget.objectName() == "display_tool_rotation"
            ]
            self.assertTrue(widgets)
            for widget in widgets:
                self.assertFalse(widget.isEnabled())
                self.assertFalse(widget.toggle_button.isEnabled())
                self.assertIn("X 与 Y", widget.toggle_button.toolTip())
            # 恢复默认：再次刷新并重新启用旋转
            receipt = controller.apply_drawing_ratio(source_id, DrawingRatio())
            self.assertTrue(receipt.ok, receipt.message)
            self.assertEqual(len(fake.refreshes), 2)
            self.assertEqual(fake.resets, [])
            self.assertTrue(self.data.drawing_ratio(source_id).is_default())
            for widget in widgets:
                self.assertTrue(widget.isEnabled())
                self.assertTrue(widget.toggle_button.isEnabled())
                self.assertEqual(widget.toggle_button.toolTip(), "Z 轴旋转")
            # 非法比例不触发刷新
            count_before = len(fake.refreshes)
            rejected = controller.apply_drawing_ratio(
                source_id, {"x": 0.0, "y": 1.0, "e": 1.0}
            )
            self.assertFalse(rejected.ok)
            self.assertEqual(len(fake.refreshes), count_before)
            # 不同单位：即使恢复默认比例也禁用旋转
            base = write_synthetic_4d(self.tmp_root / "units.npz", shape=(4, 3, 5, 4))
            data = np.load(str(base["path"]))
            payload = {key: data[key] for key in data.files}
            payload["ky_unit"] = np.asarray(["deg"])
            data.close()
            mixed_path = self.tmp_root / "mixed_units.npz"
            np.savez(str(mixed_path), **payload)
            loaded = self.data.load_source(str(mixed_path), display_name="异单位")
            self.assertTrue(loaded.ok, loaded.message)
            process_events(self.app)
            receipt = controller.apply_drawing_ratio(loaded.source_id, DrawingRatio())
            self.assertTrue(receipt.ok, receipt.message)
            for widget in widgets:
                self.assertFalse(widget.isEnabled())
                self.assertIn("X 与 Y", widget.toggle_button.toolTip())
        finally:
            controller._canvas_provider = original_provider
            process_events(self.app)


if __name__ == "__main__":
    unittest.main()
