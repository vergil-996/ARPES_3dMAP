# -*- coding: utf-8 -*-
"""2D 原图映射：E 翻转、Z 旋转、非均匀轴、半像素容差与离屏真实画布。"""
from __future__ import annotations

import math
import unittest
from dataclasses import replace

import numpy as np

from tests.builtin.test_canvas_helpers import ensure_app, make_map_snapshot


def axis_value(values, fraction):
    values = np.asarray(values, dtype=np.float64)
    return float(np.interp(float(fraction), np.linspace(0.0, 1.0, values.size), values))


def expected_viewport(u, v, *, e_flipped=False, theta_deg=0.0):
    v1 = 1.0 - v if e_flipped else v
    rad = math.radians(theta_deg)
    a = u - 0.5
    b = v1 - 0.5
    u2 = 0.5 + a * math.cos(rad) - b * math.sin(rad)
    v2 = 0.5 + a * math.sin(rad) + b * math.cos(rad)
    return 80.0 + u2 * 640.0, 540.0 - v2 * 480.0


class Map2DMappingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def make_surface(self, **kwargs):
        from bandscope.builtin.canvas.test_surfaces import OffscreenCanvas2DTestSurface

        surface = OffscreenCanvas2DTestSurface(view_id="map-view")
        self.addCleanup(surface.close)
        snapshot = make_map_snapshot(**kwargs)
        return surface, snapshot

    def test_snapshot_axis_order_moves_mask_with_data_once(self):
        surface, base = self.make_surface()
        for ny in (4, 5):
            original = base.array[:ny]
            axes = (base.axes[0], replace(base.axes[1], values=base.axes[1].values[:ny]))
            valid = np.ones_like(original, dtype=bool)
            valid[0, 1] = False
            snapshot = replace(base, array=original.T, mask=valid.T, axes=axes,
                               metadata={"array_axis_order": (0, 1)})
            with self.subTest(shape=original.shape):
                surface.set_map(snapshot)
                image = surface.snapshot
                self.assertEqual(image.metadata["array_axis_order"], (1, 0))
                self.assertFalse(image.array.flags.writeable)
                self.assertFalse(image.mask.flags.writeable)
                np.testing.assert_array_equal(image.array, original)
                np.testing.assert_array_equal(image.mask, valid)
                surface.set_map(image)
                np.testing.assert_array_equal(surface.snapshot.array, original)
                np.testing.assert_array_equal(surface.snapshot.mask, valid)
                # 旧页型已转置并声明图像顺序，但还带着输入快照的轴序元信息。
                surface.set_map(replace(image, metadata={"array_axis_order": (0, 1), "image_order": "yx"}))
                np.testing.assert_array_equal(surface.snapshot.array, original)
                self.assertEqual(surface.snapshot.metadata["array_axis_order"], (1, 0))
        with self.assertRaises(ValueError):
            surface.set_map(replace(base, mask=np.ones((1, 1), dtype=bool)))
        with self.assertRaises(ValueError):
            surface.set_map(replace(base, metadata={"array_axis_order": (1, 1)}))

    def test_uses_real_figure_canvas_with_rounded_clip_and_agg(self):
        from bandscope.ui.mpl_canvas import BandScopeFigureCanvas
        from bandscope.ui.surface_style import SURFACE_CORNER_RADIUS

        surface, snapshot = self.make_surface()
        surface.set_map(snapshot)
        self.assertIsInstance(surface.canvas, BandScopeFigureCanvas)
        self.assertEqual(surface.canvas.corner_radius, SURFACE_CORNER_RADIUS)
        self.assertGreater(SURFACE_CORNER_RADIUS, 0)
        self.assertTrue(surface.ax.images)
        self.assertEqual(surface.ax.get_xlim(), (0.0, 1.0))
        self.assertEqual(surface.ax.get_ylim(), (0.0, 1.0))
        rgba = np.asarray(surface.canvas.buffer_rgba())
        ratio = float(surface.canvas.devicePixelRatioF() or 1.0)
        self.assertEqual(rgba.shape[2], 4)
        self.assertLessEqual(abs(rgba.shape[1] - int(round(800 * ratio))), 1)
        self.assertLessEqual(abs(rgba.shape[0] - int(round(600 * ratio))), 1)
        self.assertGreater(float(rgba[..., 3].mean()), 0.0)

    def test_center_and_nonuniform_axes_map_to_physical_values(self):
        surface, snapshot = self.make_surface()
        surface.set_map(snapshot)
        xs = snapshot.axes[0].values
        ys = snapshot.axes[1].values
        # 中心：x 轴分数 0.5 落在非均匀段 0.1~0.4 的中点 = 0.25；y 轴分数 0.5 恰为 0.0。
        cx, cy = surface.map_viewport_to_data(400.0, 300.0)
        self.assertAlmostEqual(cx, axis_value(xs, 0.5), places=10)
        self.assertAlmostEqual(cx, 0.25, places=10)
        self.assertAlmostEqual(cy, axis_value(ys, 0.5), places=10)
        self.assertAlmostEqual(cy, 0.0, places=10)

        # 已知数据点 -> 逻辑像素（轴框 [80,720] × [60,540]）。
        p = surface.map_data_to_viewport(axis_value(xs, 0.25), axis_value(ys, 0.75))
        self.assertAlmostEqual(p[0], 240.0, places=6)
        self.assertAlmostEqual(p[1], 180.0, places=6)
        self.assertAlmostEqual(axis_value(xs, 0.25), 0.075, places=12)
        self.assertAlmostEqual(axis_value(ys, 0.75), 0.5, places=12)

        # 四角。
        bottom_left = surface.map_data_to_viewport(xs[0], ys[0])
        top_right = surface.map_data_to_viewport(xs[-1], ys[-1])
        self.assertAlmostEqual(bottom_left[0], 80.0, places=6)
        self.assertAlmostEqual(bottom_left[1], 540.0, places=6)
        self.assertAlmostEqual(top_right[0], 720.0, places=6)
        self.assertAlmostEqual(top_right[1], 60.0, places=6)

    def test_roundtrip_and_outside_axes(self):
        surface, snapshot = self.make_surface()
        surface.set_map(snapshot)
        xs = snapshot.axes[0].values
        ys = snapshot.axes[1].values
        for u in (0.0, 0.17, 0.5, 0.63, 1.0):
            for v in (0.0, 0.22, 0.5, 0.81, 1.0):
                data = (axis_value(xs, u), axis_value(ys, v))
                viewport = surface.map_data_to_viewport(*data)
                self.assertIsNotNone(viewport)
                back = surface.map_viewport_to_data(*viewport)
                self.assertIsNotNone(back)
                self.assertAlmostEqual(back[0], data[0], places=7)
                self.assertAlmostEqual(back[1], data[1], places=7)
                self.assertAlmostEqual(viewport[0], expected_viewport(u, v)[0], places=5)
                self.assertAlmostEqual(viewport[1], expected_viewport(u, v)[1], places=5)
        self.assertIsNone(surface.map_viewport_to_data(5.0, 5.0))
        self.assertIsNone(surface.map_viewport_to_data(790.0, 590.0))
        self.assertIsNotNone(surface.map_viewport_to_data(81.0, 61.0))

    def test_e_flip_reverses_vertical_mapping(self):
        surface, snapshot = self.make_surface()
        xs = snapshot.axes[0].values
        ys = snapshot.axes[1].values
        surface.set_map(snapshot, e_flipped=True)
        top = surface.map_viewport_to_data(400.0, 60.0001)
        bottom = surface.map_viewport_to_data(400.0, 539.9999)
        self.assertAlmostEqual(top[1], ys[0], places=3)
        self.assertAlmostEqual(bottom[1], ys[-1], places=3)
        # 数据左下角翻到左上角。
        viewport = surface.map_data_to_viewport(xs[0], ys[0])
        self.assertAlmostEqual(viewport[0], 80.0, places=5)
        self.assertAlmostEqual(viewport[1], 60.0, places=5)
        for u, v in ((0.1, 0.2), (0.35, 0.65), (0.9, 0.95)):
            data = (axis_value(xs, u), axis_value(ys, v))
            viewport = surface.map_data_to_viewport(*data)
            expected = expected_viewport(u, v, e_flipped=True)
            self.assertAlmostEqual(viewport[0], expected[0], places=5)
            self.assertAlmostEqual(viewport[1], expected[1], places=5)
            back = surface.map_viewport_to_data(*viewport)
            self.assertAlmostEqual(back[0], data[0], places=7)
            self.assertAlmostEqual(back[1], data[1], places=7)
        # 未翻转时顶部对应 y 末值；翻转后上下对调。
        surface.set_map(snapshot, e_flipped=False)
        top_unflipped = surface.map_viewport_to_data(400.0, 60.0001)
        self.assertAlmostEqual(top_unflipped[1], ys[-1], places=3)

    def test_z_rotation_swaps_axes_and_supports_arbitrary_angle(self):
        surface, snapshot = self.make_surface()
        xs = snapshot.axes[0].values
        ys = snapshot.axes[1].values
        surface.set_map(snapshot, z_rotated=True)
        # 基坐标 (0,0) 逆时针 90° -> (1,0)：右下角。
        viewport = surface.map_data_to_viewport(xs[0], ys[0])
        self.assertAlmostEqual(viewport[0], 720.0, places=5)
        self.assertAlmostEqual(viewport[1], 540.0, places=5)
        back = surface.map_viewport_to_data(*viewport)
        self.assertIsNotNone(back)
        self.assertAlmostEqual(back[0], xs[0], places=7)
        self.assertAlmostEqual(back[1], ys[0], places=7)
        for u, v in ((0.2, 0.3), (0.5, 0.5), (0.8, 0.1), (0.95, 0.85)):
            data = (axis_value(xs, u), axis_value(ys, v))
            vp = surface.map_data_to_viewport(*data)
            expected = expected_viewport(u, v, theta_deg=90.0)
            self.assertAlmostEqual(vp[0], expected[0], places=5)
            self.assertAlmostEqual(vp[1], expected[1], places=5)
            back = surface.map_viewport_to_data(*vp)
            self.assertAlmostEqual(back[0], data[0], places=7)
            self.assertAlmostEqual(back[1], data[1], places=7)
        # 任意角度来自快照 rotation_deg（如 -90°）：方向与 +90° 相反。
        rotated = make_map_snapshot(rotation_deg=-90.0)
        surface.set_map(rotated)
        vp = surface.map_data_to_viewport(xs[0], ys[0])
        self.assertAlmostEqual(vp[0], 80.0, places=5)
        self.assertAlmostEqual(vp[1], 60.0, places=5)

    def test_combined_flip_and_rotation_drag_precision(self):
        from bandscope.contracts.canvas import Handle2D

        from tests.builtin.test_canvas_helpers import RecordingTool, make_press_2d
        from bandscope.contracts.canvas import EventAction

        surface, snapshot = self.make_surface()
        xs = snapshot.axes[0].values
        ys = snapshot.axes[1].values
        surface.set_map(snapshot, e_flipped=True, z_rotated=True)
        # 翻转 + 90° 下基坐标 (0,0) -> 左下角。
        vp0 = surface.map_data_to_viewport(xs[0], ys[0])
        self.assertAlmostEqual(vp0[0], 80.0, places=5)
        self.assertAlmostEqual(vp0[1], 540.0, places=5)

        layer = surface.overlay_layer("drag", owner_plugin_id="probe.drag")
        start_data = (float(xs[2]), float(ys[2]))
        start_vp = surface.map_data_to_viewport(*start_data)
        layer.add(Handle2D("h1", start_data, hit_radius_px=9.0))

        tool = RecordingTool(
            "drag-tool",
            actions={"press": EventAction.CONSUME, "move": EventAction.CONSUME, "release": EventAction.CONSUME},
        )
        surface.set_active_tool(tool)

        action = surface.dispatch_pointer(make_press_2d("map-view", start_vp, phase="press"))
        self.assertIs(action, EventAction.CONSUME)
        self.assertTrue(surface.camera_locked)
        press_event = tool.events[-1]
        self.assertEqual(press_event.hit_handle_id, "h1")
        self.assertAlmostEqual(press_event.data_xy[0], start_data[0], places=6)
        self.assertAlmostEqual(press_event.data_xy[1], start_data[1], places=6)

        # 真实拖动：向右 37.5 px、向上 22.25 px；事件 data_xy 由视口映射，工具把点放回 data 坐标。
        target_vp = (start_vp[0] + 37.5, start_vp[1] - 22.25)
        moved_data = surface.map_viewport_to_data(*target_vp)
        self.assertIsNotNone(moved_data)
        layer.set_items([Handle2D("h1", moved_data, hit_radius_px=9.0)])
        move_event = make_press_2d("map-view", target_vp, phase="move", data_xy=moved_data, tolerance=surface.pixel_tolerance_data(*target_vp))
        action = surface.dispatch_pointer(move_event)
        self.assertIs(action, EventAction.CONSUME)
        self.assertEqual(tool.events[-1].hit_handle_id, "h1")
        # 视口→数据→视口往返精度远小于半像素。
        back_vp = surface.map_data_to_viewport(*moved_data)
        self.assertLess(abs(back_vp[0] - target_vp[0]), 1e-5)
        self.assertLess(abs(back_vp[1] - target_vp[1]), 1e-5)
        # 新位置的数据坐标确实不同于起点（旋转+翻转让两轴都发生变化）。
        self.assertGreater(abs(moved_data[0] - start_data[0]), 0.0)
        self.assertGreater(abs(moved_data[1] - start_data[1]), 0.0)

        action = surface.dispatch_pointer(make_press_2d("map-view", target_vp, phase="release", data_xy=moved_data))
        self.assertIs(action, EventAction.CONSUME)
        self.assertFalse(surface.camera_locked)
        self.assertEqual(tool.deactivated, [])

    def test_half_pixel_tolerance_scales_with_axes_and_rotation(self):
        surface, snapshot = self.make_surface()
        xs = snapshot.axes[0].values
        ys = snapshot.axes[1].values
        surface.set_map(snapshot)
        base = surface.map_viewport_to_data(400.0, 300.0)
        dx_point = surface.map_viewport_to_data(400.5, 300.0)
        dy_point = surface.map_viewport_to_data(400.0, 300.5)
        expected_dx = max(abs(dx_point[0] - base[0]), abs(dy_point[0] - base[0]))
        expected_dy = max(abs(dx_point[1] - base[1]), abs(dy_point[1] - base[1]))
        tol = surface.pixel_tolerance_data(400.0, 300.0)
        self.assertAlmostEqual(tol[0], expected_dx, places=12)
        self.assertAlmostEqual(tol[1], expected_dy, places=12)
        # 中心 x 段斜率 0.9 / 640px * 0.5px；与独立解析值一致。
        self.assertAlmostEqual(tol[0], (xs[2] - xs[1]) * 3.0 * 0.5 / 640.0, places=10)
        self.assertGreater(tol[1], 0.0)

        # 旋转 90° 后视口 x 方向对应数据另一轴，容差两个分量都非零且大于像素级。
        surface.set_map(snapshot, e_flipped=True, z_rotated=True)
        tol_rot = surface.pixel_tolerance_data(400.0, 300.0)
        self.assertGreater(tol_rot[0], 0.0)
        self.assertGreater(tol_rot[1], 0.0)
        self.assertNotAlmostEqual(tol_rot[0], tol[0], places=6)
        # 半像素移动的数据变化不超过声明的容差。
        base_rot = surface.map_viewport_to_data(400.0, 300.0)
        move_rot = surface.map_viewport_to_data(400.5, 300.0)
        self.assertLessEqual(abs(move_rot[0] - base_rot[0]), tol_rot[0] + 1e-12)
        self.assertLessEqual(abs(move_rot[1] - base_rot[1]), tol_rot[1] + 1e-12)

    def test_hit_testing_respects_viewport_radius_after_transform(self):
        from bandscope.contracts.canvas import EventAction, Handle2D

        from tests.builtin.test_canvas_helpers import RecordingTool, make_press_2d

        surface, snapshot = self.make_surface()
        xs = snapshot.axes[0].values
        ys = snapshot.axes[1].values
        surface.set_map(snapshot, e_flipped=True, z_rotated=True)
        layer = surface.overlay_layer("handles", owner_plugin_id="probe")
        handle_data = (float(xs[1]), float(ys[3]))
        layer.add(Handle2D("edge", handle_data, hit_radius_px=8.0))
        vp = surface.map_data_to_viewport(*handle_data)
        tool = RecordingTool("hit-tool", action=EventAction.PASS_THROUGH)
        surface.set_active_tool(tool)
        surface.dispatch_pointer(make_press_2d("map-view", vp, phase="press"))
        self.assertEqual(tool.events[-1].hit_handle_id, "edge")
        # 屏幕外 8+3 像素：不命中。
        surface.dispatch_pointer(make_press_2d("map-view", (vp[0] + 11.0, vp[1]), phase="press"))
        self.assertIsNone(tool.events[-1].hit_handle_id)
        self.assertIsNone(tool.events[-1].hit_overlay_id)
        # 图层清空后图形立即消失；关闭测试面后活动工具被取消。
        layer.clear()
        self.assertEqual(len(surface.overlays()), 0)
        self.assertEqual(len(surface.overlay_artists), 0)


if __name__ == "__main__":
    unittest.main()
