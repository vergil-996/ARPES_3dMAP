# -*- coding: utf-8 -*-
"""3D 几何：射线-包围盒求交、三向坐标变换、三线性采样、4D 显示口径与服务委托。"""
from __future__ import annotations

import math
import unittest
from dataclasses import replace

import numpy as np

from bandscope.contracts.canvas import (
    EventAction,
    PointerEvent2D,
    PointerEvent3D,
    RaySegment3D,
)
from bandscope.contracts.data import DataScope
from bandscope.contracts.errors import ContractError, ErrorCode
from bandscope.contracts.services import CORE_CANVAS
from tests.support.plugin2_harness import HarnessKernel

from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    linear_field_from_voxel,
    make_page,
    make_volume4d_snapshot,
    make_volume_snapshot,
)


def independent_axis_value(values, fraction):
    values = np.asarray(values, dtype=np.float64)
    n = values.size
    idx = float(fraction) * (n - 1)
    if idx <= 0.0:
        return float(values[0] + idx * (values[1] - values[0]))
    if idx >= n - 1:
        return float(values[-1] + (idx - (n - 1)) * (values[-1] - values[-2]))
    i0 = int(math.floor(idx))
    t = idx - i0
    return float(values[i0] + t * (values[i0 + 1] - values[i0]))


def independent_trilinear(volume, coords):
    data = np.asarray(volume, dtype=np.float64)
    shape = data.shape
    clipped = np.clip(coords, 0.0, np.asarray(shape, dtype=float) - 1.0)
    lo = np.floor(clipped).astype(int)
    hi = np.minimum(lo + 1, np.asarray(shape) - 1)
    t = clipped - lo
    total = 0.0
    for dx in (0, 1):
        for dy in (0, 1):
            for dz in (0, 1):
                ix = hi[0] if dx else lo[0]
                iy = hi[1] if dy else lo[1]
                iz = hi[2] if dz else lo[2]
                weight = (
                    (t[0] if dx else 1.0 - t[0])
                    * (t[1] if dy else 1.0 - t[1])
                    * (t[2] if dz else 1.0 - t[2])
                )
                total += weight * float(data[ix, iy, iz])
    return float(total)


class Volume3DGeometryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def make_surface(self, snapshot=None, **kwargs):
        from bandscope.builtin.canvas.test_surfaces import OffscreenCanvas3DTestSurface

        surface = OffscreenCanvas3DTestSurface(view_id="vol-view")
        self.addCleanup(surface.close)
        surface.set_volume(snapshot if snapshot is not None else make_volume_snapshot(), **kwargs)
        return surface

    def test_offscreen_3d_surface_is_pure_math_without_native_widget(self):
        surface = self.make_surface()
        self.assertEqual(surface.backend, "math-offscreen")
        self.assertFalse(surface.native_backend)
        self.assertIsNone(surface.widget)
        self.assertNotIn("pyvistaqt", type(surface).__module__.split("."))
        self.assertEqual(surface.geometry.viewport_size, (800.0, 600.0))
        self.assertFalse(surface.camera_locked)

    def test_center_ray_intersects_bounding_box_and_maps_three_spaces(self):
        snapshot = make_volume_snapshot(shape=(9, 7, 5))
        surface = self.make_surface(snapshot)
        camera = surface.geometry.camera
        origin_expected = np.asarray(camera.position, dtype=float)
        forward_expected = np.asarray(camera.focal_point, dtype=float) - origin_expected
        forward_expected = forward_expected / np.linalg.norm(forward_expected)
        ray = surface.pick_ray((400.0, 300.0))
        self.assertIsInstance(ray, RaySegment3D)
        np.testing.assert_allclose(ray.origin_world, origin_expected, atol=1e-12)
        np.testing.assert_allclose(ray.direction_world, forward_expected, atol=1e-12)
        self.assertAlmostEqual(float(np.linalg.norm(ray.direction_world)), 1.0, places=12)
        self.assertIsNotNone(ray.entry_world)
        self.assertIsNotNone(ray.exit_world)
        entry = np.asarray(ray.entry_world)
        exit_point = np.asarray(ray.exit_world)
        for point in (entry, exit_point):
            self.assertTrue(np.all(point >= -0.5 - 1e-9))
            self.assertTrue(np.all(point <= 0.5 + 1e-9))
            # 至少有一个面精确落在包围盒边界上。
            self.assertLess(min(abs(abs(float(v)) - 0.5) for v in point), 1e-9)
        # 入口比出口更靠近相机。
        self.assertLess(
            float(np.linalg.norm(entry - origin_expected)),
            float(np.linalg.norm(exit_point - origin_expected)),
        )
        # 体素与物理三向坐标独立复算。
        shape = snapshot.array.shape
        for world_point, voxel, data in (
            (ray.entry_world, ray.entry_voxel, ray.entry_data),
            (ray.exit_world, ray.exit_voxel, ray.exit_data),
        ):
            world = np.asarray(world_point, dtype=float)
            fraction = world + 0.5
            expected_voxel = [float(fraction[i] * (shape[i] - 1)) for i in range(3)]
            np.testing.assert_allclose(voxel, expected_voxel, atol=1e-9)
            expected_data = [
                independent_axis_value(snapshot.axes[i].values, float(fraction[i]))
                for i in range(3)
            ]
            np.testing.assert_allclose(data, expected_data, atol=1e-9)

    def test_ray_miss_and_empty_ray_profile(self):
        surface = self.make_surface()
        ray = surface.pick_ray((0.0, 0.0))
        self.assertIsNone(ray.entry_world)
        self.assertIsNone(ray.exit_world)
        self.assertIsNone(ray.entry_voxel)
        self.assertIsNone(ray.exit_voxel)
        self.assertIsNone(ray.entry_data)
        self.assertIsNone(ray.exit_data)
        profile = surface.sample_along_ray(ray, samples=32)
        self.assertEqual(profile.sample_count, 0)
        self.assertEqual(profile.world_xyz.shape, (0, 3))
        self.assertEqual(profile.voxel_ijk.shape, (0, 3))
        self.assertEqual(profile.data_xyz.shape, (0, 3))
        self.assertEqual(profile.intensity.shape, (0,))
        self.assertIs(profile.scope, DataScope.DISPLAYED_CURRENT)
        # 人工构造一条穿过体外的射线：即使没有 entry/exit 也应自行求交失败返回空。
        outside_ray = RaySegment3D(origin_world=(2.0, 2.0, 2.0), direction_world=(0.0, 0.0, 1.0))
        empty = surface.sample_along_ray(outside_ray, samples=8)
        self.assertEqual(empty.sample_count, 0)
        # 人工构造穿过原点的射线（未带 entry/exit）：样本落在包围盒内。
        manual_ray = RaySegment3D(origin_world=(0.0, -2.0, 0.0), direction_world=(0.0, 1.0, 0.0))
        manual = surface.sample_along_ray(manual_ray, samples=9)
        self.assertEqual(manual.sample_count, 9)
        np.testing.assert_allclose(manual.world_xyz[0], (0.0, -0.5, 0.0), atol=1e-12)
        np.testing.assert_allclose(manual.world_xyz[-1], (0.0, 0.5, 0.0), atol=1e-12)

    def test_coordinate_roundtrips_and_nonuniform_axes(self):
        snapshot = make_volume_snapshot(shape=(9, 7, 5))
        surface = self.make_surface(snapshot)
        xs, ys, es = (snapshot.axes[i].values for i in range(3))
        # 体素中心索引 (4,3,2) -> 世界 (0,0,0)。
        data_center = surface.map_world_to_data((0.0, 0.0, 0.0))
        self.assertIsNotNone(data_center)
        self.assertAlmostEqual(data_center[0], xs[4], places=12)
        self.assertAlmostEqual(data_center[1], ys[3], places=12)
        self.assertAlmostEqual(data_center[2], es[2], places=12)
        self.assertEqual(surface.map_data_to_world(data_center), (0.0, 0.0, 0.0))
        # 分数 (0.25, 0.75, 0.5) 世界坐标。
        world = (0.25 - 0.5, 0.75 - 0.5, 0.5 - 0.5)
        mapped = surface.map_world_to_data(world)
        expected = (
            independent_axis_value(xs, 0.25),
            independent_axis_value(ys, 0.75),
            independent_axis_value(es, 0.5),
        )
        self.assertIsNotNone(mapped)
        np.testing.assert_allclose(mapped, expected, atol=1e-12)
        np.testing.assert_allclose(surface.map_data_to_world(mapped), world, atol=1e-12)
        # 越界返回 None。
        self.assertIsNone(surface.map_world_to_data((0.6, 0.0, 0.0)))
        self.assertIsNone(surface.map_world_to_data((0.0, -0.51, 0.0)))
        self.assertIsNone(surface.map_data_to_world((float(xs.max()) + 1.0, 0.0, 0.0)))
        # 多组随机点往返。
        rng = np.random.default_rng(7)
        for _ in range(10):
            frac = rng.uniform(0.0, 1.0, size=3)
            world = tuple(float(v) for v in frac - 0.5)
            data = surface.map_world_to_data(world)
            self.assertIsNotNone(data)
            back = surface.map_data_to_world(data)
            np.testing.assert_allclose(back, world, atol=1e-9)

    def test_projection_center_right_up_and_behind_camera(self):
        surface = self.make_surface()
        camera = surface.geometry.camera
        position, forward, right, up = camera.basis()
        shown = surface.geometry.map_world_to_display((0.0, 0.0, 0.0))
        self.assertIsNotNone(shown)
        self.assertAlmostEqual(shown[0], 400.0, places=6)
        self.assertAlmostEqual(shown[1], 300.0, places=6)
        right_point = tuple(0.2 * right)
        up_point = tuple(0.2 * up)
        shown_right = surface.geometry.map_world_to_display(right_point)
        shown_up = surface.geometry.map_world_to_display(up_point)
        self.assertGreater(shown_right[0], shown[0])
        self.assertAlmostEqual(shown_right[1], shown[1], places=6)
        self.assertLess(shown_up[1], shown[0] * 0.0 + 300.0)  # 屏幕 y 向下：上方向像素更小
        self.assertAlmostEqual(shown_up[0], shown[0], places=6)
        behind = tuple(position - 0.5 * forward)
        self.assertIsNone(surface.geometry.map_world_to_display(behind))
        # data -> display 与 data -> world -> display 一致。
        snapshot = make_volume_snapshot()
        xs, ys, es = (snapshot.axes[i].values for i in range(3))
        data = (float(xs[4]), float(ys[3]), float(es[2]))
        world = surface.map_data_to_world(data)
        expected = surface.map_world_to_display(world)
        self.assertEqual(surface.map_data_to_display(data), expected)

    def test_sample_along_ray_matches_analytic_linear_field(self):
        snapshot = make_volume_snapshot(shape=(9, 7, 5))
        surface = self.make_surface(snapshot)
        ray = surface.pick_ray((400.0, 300.0))
        profile = surface.sample_along_ray(ray, samples=65)
        self.assertEqual(profile.sample_count, 65)
        self.assertEqual(profile.world_xyz.shape, (65, 3))
        self.assertEqual(profile.voxel_ijk.shape, (65, 3))
        self.assertEqual(profile.data_xyz.shape, (65, 3))
        self.assertEqual(profile.intensity.shape, (65,))
        np.testing.assert_allclose(profile.world_xyz[0], ray.entry_world, atol=1e-12)
        np.testing.assert_allclose(profile.world_xyz[-1], ray.exit_world, atol=1e-12)
        np.testing.assert_allclose(profile.voxel_ijk[0], ray.entry_voxel, atol=1e-9)
        np.testing.assert_allclose(profile.voxel_ijk[-1], ray.exit_voxel, atol=1e-9)
        # 采样均匀等距。
        steps = np.linalg.norm(np.diff(profile.world_xyz, axis=0), axis=1)
        self.assertLess(float(np.ptp(steps)), 1e-9)
        total = float(np.linalg.norm(np.asarray(ray.exit_world) - np.asarray(ray.entry_world)))
        self.assertAlmostEqual(float(steps[0]), total / 64.0, places=9)
        # 线性场三线性插值精确恢复。
        expected_linear = np.array(
            [linear_field_from_voxel(i, j, k) for i, j, k in profile.voxel_ijk]
        )
        np.testing.assert_allclose(profile.intensity, expected_linear, atol=1e-9)
        # 与独立三线性实现一致。
        expected_independent = np.array(
            [independent_trilinear(snapshot.array, voxel) for voxel in profile.voxel_ijk]
        )
        np.testing.assert_allclose(profile.intensity, expected_independent, atol=1e-9)
        # 每个采样点的物理坐标与映射一致。
        for index in (0, 10, 32, 64):
            expected_data = surface.map_world_to_data(tuple(profile.world_xyz[index]))
            np.testing.assert_allclose(profile.data_xyz[index], expected_data, atol=1e-9)
        # samples=1 取入口点；samples=0 拒绝。
        single = surface.sample_along_ray(ray, samples=1)
        self.assertEqual(single.sample_count, 1)
        np.testing.assert_allclose(single.world_xyz[0], ray.entry_world, atol=1e-12)
        with self.assertRaises(ValueError):
            surface.sample_along_ray(ray, samples=0)

    def test_trilinear_interpolation_on_random_fractional_voxels(self):
        from bandscope.builtin.canvas.geometry3d import trilinear_sample

        rng = np.random.default_rng(11)
        volume = rng.random((6, 5, 4))
        coords = np.column_stack(
            [
                rng.uniform(0.0, 5.0, size=20),
                rng.uniform(0.0, 4.0, size=20),
                rng.uniform(0.0, 3.0, size=20),
            ]
        )
        result = trilinear_sample(volume, coords)
        expected = np.array([independent_trilinear(volume, c) for c in coords])
        np.testing.assert_allclose(result, expected, atol=1e-12)

    def test_4d_scopes_distinguish_single_frame_interval_and_static(self):
        snapshot = make_volume4d_snapshot(shape=(5, 4, 3, 4))
        surface = self.make_surface(snapshot, display_scope="single_frame", frame_index=2)
        self.assertEqual(surface.display_scope, "single_frame")
        self.assertEqual(surface.frame_index, 2)
        ray = surface.pick_ray((400.0, 300.0))
        single = surface.sample_along_ray(ray, samples=17)
        self.assertEqual(single.frame_index, 2)
        self.assertIsNone(single.time_interval)
        expected_single = np.array(
            [independent_trilinear(snapshot.array[..., 2], v) for v in single.voxel_ijk]
        )
        np.testing.assert_allclose(single.intensity, expected_single, atol=1e-9)

        surface.set_volume(snapshot, display_scope="time_interval_sum", time_interval=(0.0, 25.0))
        self.assertEqual(surface.time_interval, (0.0, 25.0))
        interval = surface.sample_along_ray(ray, samples=17)
        self.assertEqual(interval.time_interval, (0.0, 25.0))
        self.assertIsNone(interval.frame_index)
        summed = snapshot.array[..., :3].astype(np.float64).sum(axis=3)
        expected_interval = np.array(
            [independent_trilinear(summed, v) for v in interval.voxel_ijk]
        )
        np.testing.assert_allclose(interval.intensity, expected_interval, atol=1e-9)
        self.assertFalse(np.allclose(single.intensity, interval.intensity))

        # static_3d + 4D 默认整段相加；指定 frame_index / time_interval 时走对应口径。
        surface.set_volume(snapshot)
        static_profile = surface.sample_along_ray(ray, samples=17)
        full_sum = snapshot.array.astype(np.float64).sum(axis=3)
        expected_static = np.array(
            [independent_trilinear(full_sum, v) for v in static_profile.voxel_ijk]
        )
        np.testing.assert_allclose(static_profile.intensity, expected_static, atol=1e-9)
        self.assertNotAlmostEqual(float(static_profile.intensity[0]), float(interval.intensity[0]))

        surface.set_volume(snapshot, display_scope="static_3d", frame_index=1)
        self.assertEqual(surface.frame_index, 1)
        frame_profile = surface.sample_along_ray(ray, samples=5)
        expected_frame = np.array(
            [independent_trilinear(snapshot.array[..., 1], v) for v in frame_profile.voxel_ijk]
        )
        np.testing.assert_allclose(frame_profile.intensity, expected_frame, atol=1e-9)

        surface.set_volume(snapshot, display_scope="static_3d", time_interval=(10.0, 60.0))
        self.assertEqual(surface.time_interval, (10.0, 60.0))
        segment_profile = surface.sample_along_ray(ray, samples=5)
        segment_sum = snapshot.array[..., 1:].astype(np.float64).sum(axis=3)
        expected_segment = np.array(
            [independent_trilinear(segment_sum, v) for v in segment_profile.voxel_ijk]
        )
        np.testing.assert_allclose(segment_profile.intensity, expected_segment, atol=1e-9)

        # 非法口径组合拒绝。
        with self.assertRaises(ValueError):
            surface.set_volume(snapshot, display_scope="single_frame")
        with self.assertRaises(ValueError):
            surface.set_volume(snapshot, display_scope="single_frame", frame_index=9)
        with self.assertRaises(ValueError):
            surface.set_volume(snapshot, display_scope="time_interval_sum", time_interval=(100.0, 120.0))
        with self.assertRaises(ValueError):
            surface.set_volume(snapshot, display_scope="bogus")
        with self.assertRaises(ValueError):
            surface.set_volume(make_volume_snapshot(), display_scope="single_frame", frame_index=0)

    def test_scope_param_validation_and_data_scope_metadata(self):
        snapshot = make_volume_snapshot()
        surface = self.make_surface(snapshot)
        ray = surface.pick_ray((400.0, 300.0))
        profile = surface.sample_along_ray(ray, samples=9, scope="displayed_current")
        self.assertIs(profile.scope, DataScope.DISPLAYED_CURRENT)
        for scope in ("page_raw", "source_raw"):
            with self.subTest(scope=scope):
                with self.assertRaises(ContractError) as ctx:
                    surface.sample_along_ray(ray, samples=9, scope=scope)
                self.assertIs(ctx.exception.code, ErrorCode.INPUT_UNAVAILABLE)
        with self.assertRaises(ContractError) as ctx:
            surface.sample_along_ray(ray, samples=9, scope="bad-scope")
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)

    def test_masked_voxels_do_not_contaminate_zero_weight_neighbours(self):
        snapshot = make_volume_snapshot()
        valid = np.ones(snapshot.array.shape, dtype=bool)
        valid[4, 3, 2] = False
        axes = tuple(replace(axis, values=axis.values[::-1]) for axis in snapshot.axes)
        surface = self.make_surface(replace(snapshot, mask=valid, axes=axes, frame_index=3))
        ray = RaySegment3D(origin_world=(0.0, 0.0, -1.0), direction_world=(0.0, 0.0, 1.0))
        profile = surface.sample_along_ray(ray, samples=9)
        self.assertEqual(profile.frame_index, 3)
        np.testing.assert_allclose(profile.data_xyz[::2, 2], axes[2].values)
        np.testing.assert_allclose(profile.intensity[::2], [3.75, 3.875, np.nan, 4.125, 4.25])
        self.assertTrue(np.isnan(profile.intensity[3:6]).all())
        np.testing.assert_allclose(profile.intensity[[1, 7]], [3.8125, 4.1875])
        self.assertEqual(snapshot.array[4, 3, 2], 4.0)
        with self.assertRaises(ValueError):
            surface.set_volume(replace(snapshot, mask=valid[:, :1, :]))
        with self.assertRaises(ValueError):
            surface.set_volume(replace(snapshot, metadata={"array_axis_order": (1, 0, 2)}))

    def test_scan_uses_actual_frames_and_per_frame_mask(self):
        base = make_volume4d_snapshot(shape=(3, 3, 3, 4))
        values = np.broadcast_to([1., 10., 100., 1000.], base.array.shape).copy()
        values[1, 1, 0, 1] = np.nan
        mask = np.ones_like(values, dtype=bool)
        mask[1, 1, 1, 2] = False
        mask[1, 1, 2, 1:3] = False
        scan = replace(base.scan, values=np.array([60., 25., 10., 0.]))
        snapshot = replace(base, scan=scan, array=values, mask=mask)
        ray = RaySegment3D(origin_world=(0.0, 0.0, -1.0), direction_world=(0.0, 0.0, 1.0))
        surface = self.make_surface(snapshot, display_scope="time_interval_sum", time_interval=(10., 25.))
        summed = surface.sample_along_ray(ray, samples=3)
        self.assertEqual(summed.time_interval, (10., 25.))
        np.testing.assert_allclose(summed.intensity, [100., 10., np.nan])
        surface.set_volume(snapshot, display_scope="single_frame", frame_index=2)
        np.testing.assert_allclose(surface.sample_along_ray(ray, samples=3).intensity, [100., np.nan, np.nan])
        surface.set_volume(snapshot)
        np.testing.assert_allclose(surface.sample_along_ray(ray, samples=3).intensity, [1101., 1011., 1001.])
        with self.assertRaises(ValueError):
            surface.set_volume(snapshot, frame_index=2, time_interval=(10., 25.))


class Service3DDelegationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        from bandscope.builtin.canvas.entry import CanvasPlugin

        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)

    def test_same_ray_tracks_display_changes_and_refuses_unavailable_scopes(self):
        snapshot = make_volume_snapshot(shape=(9, 7, 5))
        provider = FakePageProvider("probe:ray", surface_kind="3d", model=snapshot)
        self.kernel.activate(ContribPlugin(page_types=[provider]), plugin_id="probe.volume")
        page = make_page("p-ray", "probe:ray", "probe.volume")
        self.canvas.attach_view("volume", page, None)
        self.assertFalse(self.canvas._views["volume"].surface.native_backend)
        ray = self.canvas.pick_3d_ray("volume", 400., 300.)
        for offset in (0., 100.):
            if offset:
                provider.model = replace(snapshot, array=snapshot.array + offset)
                self.assertEqual(self.canvas.notify_page_updated(page), 1)
            profile = self.canvas.sample_volume_along_ray("volume", ray, samples=5)
            self.assertIs(profile.scope, DataScope.DISPLAYED_CURRENT)
            self.assertAlmostEqual(profile.intensity[2], 4. + offset)
            np.testing.assert_allclose(profile.intensity, [
                linear_field_from_voxel(*point) + offset for point in profile.voxel_ijk
            ])
            for scope in ("source_raw", "page_raw"):
                with self.subTest(offset=offset, scope=scope):
                    with self.assertRaises(ContractError) as ctx:
                        self.canvas.sample_volume_along_ray("volume", ray, scope=scope)
                    self.assertIs(ctx.exception.code, ErrorCode.INPUT_UNAVAILABLE)

    def test_service_delegates_ray_sampling_and_mapping_without_native_qvtk(self):
        snapshot = make_volume_snapshot(shape=(9, 7, 5))
        provider = FakePageProvider("probe:volume3d", surface_kind="3d", model=snapshot)
        self.kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id="probe.volume"
        )
        page = make_page("p3", "probe:volume3d", "probe.volume")
        controller = self.canvas.attach_view("svc-3d", page, None)
        self.assertIsNotNone(controller.widget())
        self.assertEqual(tuple(self.canvas.attached_views()), ("svc-3d",))
        surface = self.canvas._views["svc-3d"].controller.surface
        self.assertIsNotNone(surface)
        self.assertFalse(surface.native_backend)
        self.assertEqual(provider.compute_calls[0][0].page_id, "p3")

        ray = self.canvas.pick_3d_ray("svc-3d", 400.0, 300.0)
        self.assertIsNotNone(ray.entry_world)
        profile = self.canvas.sample_volume_along_ray("svc-3d", ray, samples=33)
        self.assertEqual(profile.view_id, "svc-3d")
        self.assertEqual(profile.sample_count, 33)
        expected = np.array(
            [linear_field_from_voxel(i, j, k) for i, j, k in profile.voxel_ijk]
        )
        np.testing.assert_allclose(profile.intensity, expected, atol=1e-9)

        self.assertEqual(
            self.canvas.map_3d_world_to_data("svc-3d", (-0.25, 0.25, 0.0)),
            surface.map_world_to_data((-0.25, 0.25, 0.0)),
        )
        self.assertEqual(
            self.canvas.map_3d_data_to_world("svc-3d", surface.map_world_to_data((0.0, 0.0, 0.0))),
            (0.0, 0.0, 0.0),
        )
        self.assertEqual(
            self.canvas.map_3d_world_to_display("svc-3d", (0.0, 0.0, 0.0)),
            (400.0, 300.0),
        )
        self.assertIsNone(self.canvas.map_3d_world_to_data("missing", (0.0, 0.0, 0.0)))
        self.assertIsNone(self.canvas.map_3d_world_to_display("missing", (0.0, 0.0, 0.0)))
        self.assertIsNone(self.canvas.map_2d_viewport_to_data("svc-3d", 400.0, 300.0))

        with self.assertRaises(ContractError) as ctx:
            self.canvas.pick_3d_ray("missing", 10.0, 10.0)
        self.assertIs(ctx.exception.code, ErrorCode.SURFACE_UNAVAILABLE)
        with self.assertRaises(ContractError) as ctx:
            self.canvas.sample_volume_along_ray("missing", ray)
        self.assertIs(ctx.exception.code, ErrorCode.SURFACE_UNAVAILABLE)
        with self.assertRaises(ContractError) as ctx:
            self.canvas.sample_volume_along_ray("svc-3d", ray, samples=0)
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)
        with self.assertRaises(ContractError) as ctx:
            self.canvas.sample_volume_along_ray("svc-3d", ray, scope="bogus")
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)

    def test_service_4d_snapshot_uses_snapshot_scope_metadata(self):
        snapshot = make_volume4d_snapshot(shape=(5, 4, 3, 4))
        provider = FakePageProvider("probe:volume4d", surface_kind="3d", model=snapshot)
        self.kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id="probe.volume4d"
        )
        page = make_page("p4", "probe:volume4d", "probe.volume4d")
        controller = self.canvas.attach_view("svc-4d", page, None)
        self.assertIsNotNone(controller.widget())
        surface = self.canvas._views["svc-4d"].controller.surface
        self.assertEqual(surface.display_scope, "static_3d")
        # 通过页面更新换入带 frame_index 的 4D 快照 -> 单帧口径。
        single_snapshot = replace(snapshot, frame_index=2, time_interval=None)
        provider.model = single_snapshot
        updated_page = make_page("p4", "probe:volume4d", "probe.volume4d", title="frame 2")
        self.assertEqual(self.canvas.notify_page_updated(updated_page), 1)
        self.assertEqual(surface.frame_index, 2)
        ray = self.canvas.pick_3d_ray("svc-4d", 400.0, 300.0)
        profile = self.canvas.sample_volume_along_ray("svc-4d", ray, samples=11)
        self.assertEqual(profile.frame_index, 2)
        expected = np.array(
            [independent_trilinear(snapshot.array[..., 2], v) for v in profile.voxel_ijk]
        )
        np.testing.assert_allclose(profile.intensity, expected, atol=1e-9)


if __name__ == "__main__":
    unittest.main()
