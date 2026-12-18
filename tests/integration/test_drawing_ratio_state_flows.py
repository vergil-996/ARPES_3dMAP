# -*- coding: utf-8 -*-
"""绘制比例与旋转可用性在切源、原地定标、轴重排、保存重开后的保持（离屏，合成数据）。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_PERSISTENCE,
    CORE_WORKSPACE,
    EXT_UI_SLOTS,
)
from bandscope.core.drawing_ratio import world_lengths
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    make_home,
    page_view,
    process_events,
    synthetic_3d,
    synthetic_4d,
    wait_until,
    wait_view_snapshot,
)


class DrawingRatioStateFlowsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-ratio-flows-")
        self.tmp_root = Path(self._tmp.name)
        self.runtimes = []

    def tearDown(self):
        for runtime in self.runtimes:
            try:
                runtime.shutdown()
            except Exception:
                pass
        process_events(self.app, rounds=3)
        self._tmp.cleanup()

    def boot(self, name="runtime"):
        runtime, receipt = boot_flow_runtime(self.tmp_root, name=name)
        self.runtimes.append(runtime)
        self.assertTrue(receipt.ok, receipt)
        return runtime

    def services(self, runtime):
        return (
            runtime.services.lookup(CORE_WORKSPACE),
            runtime.services.lookup(CORE_DATA),
            runtime.services.lookup(CORE_CANVAS),
            runtime.services.lookup("builtin.display_controls.state"),
        )

    def expected_lengths(self, data, source_id):
        ratio = data.drawing_ratio(source_id)
        default = data.default_drawing_ratio(source_id)
        return tuple(float(value) for value in world_lengths(ratio, default.lengths))

    def set_ratio(self, runtime, data, source_id, ratio):
        """经外壳命令提交绘制比例（与对话框同一条刷新链路：刷新该源全部视图）。"""
        shell = runtime.services.lookup("core.shell")
        receipt = shell.execute_command(
            "builtin.data.set_drawing_ratio", source_id=source_id, ratio=dict(ratio)
        )
        self.assertTrue(receipt.ok, receipt)
        self.assertTrue(receipt.result.ok, receipt.result)
        return data.drawing_ratio(source_id).as_mapping()

    def surface_for(self, canvas, page_id):
        _snapshot, surface, view_id = wait_view_snapshot(
            canvas, page_id, timeout=10.0, app=self.app
        )
        self.assertIsNotNone(surface)
        return surface, view_id

    def assert_lengths(self, surface, expected):
        self.assertTrue(
            wait_until(
                lambda: np.allclose(surface.geometry.render_span, expected),
                timeout=10.0,
                app=self.app,
            ),
            tuple(surface.geometry.render_span),
        )

    def rotation_widget(self, runtime):
        for contribution in runtime.extensions.contributions(EXT_UI_SLOTS):
            if getattr(contribution, "item_id", "") == "anchor:tool.rotation":
                instance = runtime.active_instance("builtin.display_controls")
                widget = contribution.widget_factory(None, instance.context)
                self.addCleanup(widget.deleteLater)
                return widget
        self.fail("未找到 anchor:tool.rotation 槽位贡献")

    # ------------------------------------------------------------------ 切源
    def test_ratio_and_rotation_stay_with_their_source_across_switches(self):
        runtime = self.boot()
        workspace, data, canvas, state = self.services(runtime)
        fixture_a = synthetic_4d(self.tmp_root / "a.npz", shape=(4, 3, 5, 4))
        fixture_b = synthetic_3d(
            self.tmp_root / "b.npz",
            shape=(2, 4, 3),
            kx=[-1.0, 1.0],
            ky=[-2.0, -0.5, 0.5, 2.0],
            energy=[0.9, 0.0, -0.9],
        )
        source_a = load_source_via_command(
            runtime, fixture_a["path"], display_name="源A", auto_open=False)
        home_a = make_home(workspace, source_a, params={"frame_index": 0}, title="主页A")
        surface_a, view_a = self.surface_for(canvas, home_a.page_id)
        # 1.x 口径：X/Y 同单位按绝对跨度，最长轴归一到 200，E 取两者平均。
        self.assert_lengths(surface_a, (160.0, 200.0, 180.0))
        self.assertTrue(state.rotation_allowed(view_a))
        self.assertEqual(
            self.set_ratio(runtime, data, source_a, {"x": 2.0, "y": 1.0, "e": 1.0}),
            {"x": 2.0, "y": 1.0, "e": 1.0},
        )
        expected_a = self.expected_lengths(data, source_a)
        self.assertEqual(expected_a, (320.0, 200.0, 180.0))
        self.assert_lengths(surface_a, expected_a)
        self.assertFalse(state.rotation_allowed(view_a))

        source_b = load_source_via_command(
            runtime, fixture_b["path"], display_name="源B", auto_open=False)
        home_b = make_home(workspace, source_b, params={}, title="主页B")
        surface_b, view_b = self.surface_for(canvas, home_b.page_id)
        self.assertEqual(
            data.drawing_ratio(source_b).as_mapping(), {"x": 1.0, "y": 1.0, "e": 1.0})
        self.assert_lengths(surface_b, (100.0, 200.0, 150.0))
        self.assertTrue(state.rotation_allowed(view_b))

        widget = self.rotation_widget(runtime)
        widget.bind_view(view_b)
        self.assertTrue(widget.isEnabled())

        switched = workspace.switch_source(source_a)
        self.assertTrue(switched.ok, switched.message)
        process_events(self.app, rounds=4)
        self.assertEqual(workspace.active_source_id(), source_a)
        self.assertEqual(
            data.drawing_ratio(source_a).as_mapping(), {"x": 2.0, "y": 1.0, "e": 1.0})
        self.assertEqual(
            data.drawing_ratio(source_b).as_mapping(), {"x": 1.0, "y": 1.0, "e": 1.0})
        self.assert_lengths(surface_a, expected_a)
        self.assert_lengths(surface_b, (100.0, 200.0, 150.0))
        self.assertFalse(state.rotation_allowed(view_a))
        self.assertTrue(state.rotation_allowed(view_b))
        widget.bind_view(view_a)
        self.assertFalse(widget.isEnabled())

        switched_back = workspace.switch_source(source_b)
        self.assertTrue(switched_back.ok, switched_back.message)
        process_events(self.app, rounds=4)
        self.assertEqual(workspace.active_source_id(), source_b)
        self.assertTrue(state.rotation_allowed(view_b))
        self.assertFalse(state.rotation_allowed(view_a))

    # ------------------------------------------------------------------ 定标
    def test_ratio_survives_inplace_calibration_and_guard_compares_x_and_y(self):
        runtime = self.boot()
        workspace, data, canvas, state = self.services(runtime)
        fixture = synthetic_4d(
            self.tmp_root / "cal.npz",
            shape=(4, 3, 5, 4),
            energy=[1.6, 0.8, 0.0, -0.8, -1.6],
        )
        source_id = load_source_via_command(
            runtime, fixture["path"], display_name="定标源", auto_open=False)
        home = make_home(workspace, source_id, params={"frame_index": 0}, title="主页")
        surface, view_id = self.surface_for(canvas, home.page_id)
        self.set_ratio(runtime, data, source_id, {"x": 1.0, "y": 1.0, "e": 2.0})
        # 1.x 守卫只比较 X 与 Y：E 倍率不同不影响旋转。
        self.assertTrue(state.rotation_allowed(view_id))
        self.assert_lengths(surface, self.expected_lengths(data, source_id))

        cal = runtime.active_instance("builtin.calibration").plugin.runtime
        outcome = cal.apply_momentum(
            (0.0, 0.0), (1.0, 2.0), 3.5, "Å⁻¹", zero_point=(1.0, 1.0), page_id=home.page_id)
        self.assertTrue(outcome.get("ok"), outcome)
        self.assertEqual(
            data.drawing_ratio(source_id).as_mapping(), {"x": 1.0, "y": 1.0, "e": 2.0})
        self.assert_lengths(surface, self.expected_lengths(data, source_id))
        self.assertTrue(state.rotation_allowed(view_id))

        energy_outcome = cal.apply_energy(4.0, 1.0, 0.5, "eV", page_id=home.page_id)
        self.assertTrue(energy_outcome.get("ok"), energy_outcome)
        self.assertEqual(
            data.drawing_ratio(source_id).as_mapping(), {"x": 1.0, "y": 1.0, "e": 2.0})
        self.assert_lengths(surface, self.expected_lengths(data, source_id))
        self.assertTrue(state.rotation_allowed(view_id))

    # ------------------------------------------------------------------ 轴重排
    def test_ratio_and_guard_after_inplace_axis_reassignment(self):
        runtime = self.boot()
        workspace, data, canvas, state = self.services(runtime)
        fixture = synthetic_4d(self.tmp_root / "axes.npz", shape=(4, 3, 5, 4))
        source_id = load_source_via_command(
            runtime, fixture["path"], display_name="改轴源", auto_open=False)
        home = make_home(workspace, source_id, params={"frame_index": 0}, title="主页")
        surface, view_id = self.surface_for(canvas, home.page_id)
        self.set_ratio(runtime, data, source_id, {"x": 2.0, "y": 1.0, "e": 1.0})
        self.assertFalse(state.rotation_allowed(view_id))

        controller = runtime.active_instance("builtin.data").plugin.ui_controller
        dialog = controller.build_axis_dialog(source_id)
        self.assertIsNotNone(dialog)
        try:
            self.assertFalse(dialog.is_new_source_target())
            combo = dialog._rows["X"]["coordinate"]
            index_pos = combo.findData("")
            self.assertGreaterEqual(index_pos, 0)
            combo.setCurrentIndex(index_pos)
            applied = controller.apply_axis_dialog(dialog, source_id=source_id)
            self.assertTrue(applied.ok, applied.message)
        finally:
            dialog.deleteLater()
            process_events(self.app)
        self.assertEqual(
            data.drawing_ratio(source_id).as_mapping(), {"x": 2.0, "y": 1.0, "e": 1.0})
        # X 改为索引坐标后与 Y 单位不同：默认长度回到等长，守卫拒绝旋转。
        expected = self.expected_lengths(data, source_id)
        self.assertEqual(tuple(round(value, 6) for value in expected), (400.0, 200.0, 200.0))
        self.assert_lengths(surface, expected)
        self.assertFalse(state.rotation_allowed(view_id))

    # ------------------------------------------------------------------ 保存重开
    def test_saved_recipe_restores_ratio_lengths_and_rotation_availability(self):
        runtime = self.boot("ratio-save")
        workspace, data, canvas, state = self.services(runtime)
        fixture = synthetic_4d(self.tmp_root / "save.npz", shape=(4, 3, 5, 4))
        source_id = load_source_via_command(
            runtime, fixture["path"], display_name="保存源", auto_open=False)
        home = make_home(workspace, source_id, params={"frame_index": 0}, title="主页")
        _surface, view_id = self.surface_for(canvas, home.page_id)
        ratio = {"x": 1.5, "y": 0.8, "e": 1.2}
        self.assertEqual(self.set_ratio(runtime, data, source_id, ratio), ratio)
        self.assertFalse(state.rotation_allowed(view_id))
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "ratio.bsview.json"
        saved = persistence.save_recipe(str(recipe_path))
        self.assertTrue(saved.ok, saved.message)

        runtime2 = self.boot("ratio-reopen")
        workspace2, data2, canvas2, state2 = self.services(runtime2)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        loaded = persistence2.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        page2 = workspace2.list_pages()[0]
        surface2, view2 = self.surface_for(canvas2, page2.page_id)
        self.assertEqual(data2.drawing_ratio(page2.source_id).as_mapping(), ratio)
        expected = self.expected_lengths(data2, page2.source_id)
        self.assertEqual(
            tuple(round(value, 6) for value in expected), (240.0, 160.0, 216.0))
        self.assert_lengths(surface2, expected)
        self.assertFalse(state2.rotation_allowed(view2))
        widget = self.rotation_widget(runtime2)
        widget.bind_view(view2)
        self.assertFalse(widget.isEnabled())

    def test_saved_recipe_restores_rotation_angle_when_ratio_is_isotropic(self):
        runtime = self.boot("rotation-save")
        workspace, data, canvas, state = self.services(runtime)
        fixture = synthetic_4d(self.tmp_root / "rotation.npz", shape=(4, 3, 5, 4))
        source_id = load_source_via_command(
            runtime, fixture["path"], display_name="旋转源", auto_open=False)
        home = make_home(workspace, source_id, params={"frame_index": 0}, title="主页")
        _surface, view_id = self.surface_for(canvas, home.page_id)
        self.assertTrue(state.rotation_allowed(view_id))
        self.assertIsNotNone(state.commit_rotation(view_id, 15.0))
        self.assertAlmostEqual(state.rotation(view_id).angle, 15.0, places=6)
        persistence = runtime.services.lookup(CORE_PERSISTENCE)
        recipe_path = self.tmp_root / "rotation.bsview.json"
        saved = persistence.save_recipe(str(recipe_path))
        self.assertTrue(saved.ok, saved.message)

        runtime2 = self.boot("rotation-reopen")
        workspace2, _data2, canvas2, state2 = self.services(runtime2)
        persistence2 = runtime2.services.lookup(CORE_PERSISTENCE)
        loaded = persistence2.load_recipe(str(recipe_path))
        self.assertTrue(loaded.ok, loaded.message)
        page2 = workspace2.list_pages()[0]
        _surface2, view2 = self.surface_for(canvas2, page2.page_id)
        self.assertTrue(state2.rotation_allowed(view2))
        self.assertAlmostEqual(state2.rotation(view2).angle, 15.0, places=6)


if __name__ == "__main__":
    unittest.main()
