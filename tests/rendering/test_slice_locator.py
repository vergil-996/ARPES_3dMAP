"""数据体小图的纯计算：降采样、坐标换算、整块标记几何与投影。"""
import os
import unittest

import numpy as np

from bandscope.core.data_scope import DataScopeDescriptor, ScopedSpatialArray
from bandscope.rendering import slice_locator as locator


class DownsampleTests(unittest.TestCase):
    def test_block_mean_averages_each_block(self):
        volume = np.arange(8, dtype=np.float32).reshape(2, 2, 2)
        small, strides = locator.downsample_volume(volume, max_axis=1)
        self.assertEqual(strides, (2, 2, 2))
        self.assertEqual(small.shape, (1, 1, 1))
        self.assertAlmostEqual(float(small[0, 0, 0]), 3.5)

    def test_non_divisible_shape_trims_the_tail(self):
        volume = np.zeros((7, 5, 3), dtype=np.float32)
        small, strides = locator.downsample_volume(volume, max_axis=4)
        self.assertEqual(strides, (2, 2, 1))
        self.assertEqual(small.shape, (3, 2, 3))

    def test_partial_nan_block_ignores_missing_voxels(self):
        volume = np.ones((2, 1, 1), dtype=np.float32)
        volume[0, 0, 0] = np.nan
        small, _strides = locator.downsample_volume(volume, max_axis=1)
        self.assertEqual(small.shape, (1, 1, 1))
        self.assertAlmostEqual(float(small[0, 0, 0]), 1.0)

    def test_fully_missing_block_stays_nan(self):
        volume = np.full((1, 1, 2), np.nan, dtype=np.float32)
        small, _strides = locator.downsample_volume(volume, max_axis=1)
        self.assertTrue(np.isnan(small).all())

    def test_stride_mode_takes_every_nth_sample(self):
        volume = np.arange(6, dtype=np.float32).reshape(6, 1, 1)
        small, strides = locator.downsample_volume(volume, max_axis=3, mode="stride")
        self.assertEqual(strides, (2, 1, 1))
        np.testing.assert_array_equal(
            small.reshape(-1), np.array([0.0, 2.0, 4.0], dtype=np.float32)
        )

    def test_small_volume_is_returned_unchanged(self):
        volume = np.zeros((2, 2, 2), dtype=np.float32)
        small, strides = locator.downsample_volume(volume, max_axis=8)
        self.assertEqual(strides, (1, 1, 1))
        self.assertEqual(small.shape, (2, 2, 2))

    def test_rejects_non_3d_input(self):
        with self.assertRaises(ValueError):
            locator.downsample_volume(np.zeros((2, 2)))


class SlabTests(unittest.TestCase):
    def setUp(self):
        volume = np.zeros((4, 5, 6), dtype=np.float32)
        _small, self.frame = locator.prepare_locator_volume(volume, max_axis=8)

    def test_slab_holds_both_end_faces(self):
        corners = self.frame.slab_corners(2, 1.0, 4.0)
        self.assertEqual(corners.shape, (8, 3))
        np.testing.assert_allclose(
            corners[:4], self.frame.plate_corners(2, 1.0)
        )
        np.testing.assert_allclose(
            corners[4:], self.frame.plate_corners(2, 4.0)
        )

    def test_zero_thickness_slab_is_one_plate(self):
        corners = self.frame.slab_corners(1, 2.0, 2.0)
        np.testing.assert_allclose(corners[:4], corners[4:])

    def test_slab_spans_the_whole_in_plane_extent(self):
        corners = self.frame.slab_corners(0, 1.0, 2.0)
        self.assertEqual(sorted(set(corners[:, 1])), [0.0, 4 * self.frame.spacing[1]])
        self.assertEqual(sorted(set(corners[:, 2])), [0.0, 5 * self.frame.spacing[2]])


class FrameTests(unittest.TestCase):
    def test_frame_uses_full_domain_spacing(self):
        volume = np.zeros((5, 7, 9), dtype=np.float32)
        small, frame = locator.prepare_locator_volume(volume, max_axis=4)
        self.assertEqual(frame.origin_index, (0, 0, 0))
        self.assertEqual(frame.full_shape, (5, 7, 9))
        self.assertAlmostEqual(frame.spacing[0], locator.WORLD_SPAN / 4.0)
        self.assertEqual(frame.extent_index[0], (small.shape[0] - 1) * frame.strides[0])

    def test_scoped_volume_keeps_absolute_indices(self):
        descriptor = DataScopeDescriptor("roi", (10, 12, 14, 3), (2, 7, 3, 9, 4, 11))
        values = np.zeros((6, 7, 8), dtype=np.float32)
        scoped = ScopedSpatialArray(values, descriptor)
        _small, frame = locator.prepare_locator_volume(scoped, max_axis=8)
        self.assertEqual(frame.origin_index, (2, 3, 4))
        self.assertEqual(frame.full_shape, (10, 12, 14))
        self.assertEqual(frame.extent_index, (7, 9, 11))
        np.testing.assert_allclose(frame.world((2, 3, 4)), (0.0, 0.0, 0.0))
        np.testing.assert_allclose(
            frame.world((7, 9, 11)),
            (5 * frame.spacing[0], 6 * frame.spacing[1], 7 * frame.spacing[2]),
        )

    def test_scoped_frame_reports_domain_geometry(self):
        descriptor = DataScopeDescriptor("roi", (10, 12, 14, 3), (2, 7, 3, 9, 4, 11))
        values = np.zeros((6, 7, 8), dtype=np.float32)
        scoped = ScopedSpatialArray(values, descriptor)
        _small, frame = locator.prepare_locator_volume(scoped, max_axis=8)
        self.assertTrue(frame.is_cropped)
        self.assertEqual(frame.scope_bounds, (2, 7, 3, 9, 4, 11))
        self.assertEqual(frame.domain_index, (9, 11, 13))
        domain = frame.domain_corners()
        np.testing.assert_allclose(
            domain.min(axis=0),
            (-2 * frame.spacing[0], -3 * frame.spacing[1], -4 * frame.spacing[2]),
        )
        np.testing.assert_allclose(
            domain.max(axis=0),
            (7 * frame.spacing[0], 8 * frame.spacing[1], 9 * frame.spacing[2]),
        )
        np.testing.assert_allclose(frame.framing_corners(), domain)

    def test_plain_frame_is_not_cropped_and_keeps_the_rendered_box(self):
        volume = np.zeros((7, 5, 3), dtype=np.float32)
        _small, frame = locator.prepare_locator_volume(volume, max_axis=4)
        self.assertFalse(frame.is_cropped)
        self.assertEqual(frame.scope_bounds, (0, 6, 0, 4, 0, 2))
        np.testing.assert_allclose(frame.framing_corners(), frame.box_corners())

    def test_plate_spans_the_whole_in_plane_extent(self):
        volume = np.zeros((4, 5, 6), dtype=np.float32)
        _small, frame = locator.prepare_locator_volume(volume, max_axis=8)
        corners = frame.plate_corners(2, 2.5)
        self.assertEqual(corners.shape, (4, 3))
        np.testing.assert_allclose(corners[:, 2], np.full(4, 2.5 * frame.spacing[2]))
        self.assertEqual(sorted(set(corners[:, 0])), [0.0, 3 * frame.spacing[0]])
        self.assertEqual(sorted(set(corners[:, 1])), [0.0, 4 * frame.spacing[1]])

    def test_axis_endpoints_follow_the_rendered_extent(self):
        volume = np.zeros((7, 5, 3), dtype=np.float32)
        _small, frame = locator.prepare_locator_volume(volume, max_axis=4)
        start, end = frame.axis_endpoints(0)
        self.assertAlmostEqual(float(start[0]), 0.0)
        self.assertAlmostEqual(float(end[0]), frame.extent_index[0] * frame.spacing[0])


class ProjectionTests(unittest.TestCase):
    def setUp(self):
        volume = np.zeros((6, 7, 8), dtype=np.float32)
        self.small, self.frame = locator.prepare_locator_volume(volume, max_axis=4)
        self.camera = locator.camera_spec(self.frame)
        self.projection = locator.parallel_projection(self.camera, (160, 120))

    def test_projection_is_affine(self):
        corners = self.frame.box_corners()
        pixels = self.projection.project(corners)
        matrix, residual = locator.fit_affine_projection(corners, pixels)
        self.assertLess(residual, 1e-6)
        np.testing.assert_allclose(matrix, self.projection.matrix, atol=1e-6)

    def test_equal_world_steps_map_to_equal_pixel_steps(self):
        start, end = self.frame.axis_endpoints(1)
        pixels = self.projection.project(np.linspace(start, end, 5))
        steps = np.diff(pixels, axis=0)
        self.assertTrue(np.allclose(steps, steps[0], atol=1e-6))

    def test_box_stays_inside_the_viewport(self):
        pixels = self.projection.project(self.frame.box_corners())
        self.assertTrue(np.all(pixels[:, 0] >= 0.0))
        self.assertTrue(np.all(pixels[:, 0] <= 160.0))
        self.assertTrue(np.all(pixels[:, 1] >= 0.0))
        self.assertTrue(np.all(pixels[:, 1] <= 120.0))

    def test_fit_requires_four_points(self):
        with self.assertRaises(ValueError):
            locator.fit_affine_projection(np.zeros((3, 3)), np.zeros((3, 2)))

    def test_rotating_the_camera_moves_the_projection(self):
        rotated = locator.parallel_projection(
            locator.camera_spec(self.frame, azimuth=120.0, elevation=10.0), (160, 120)
        )
        corners = self.frame.box_corners()
        self.assertFalse(np.allclose(rotated.project(corners), self.projection.project(corners)))

    def test_flip_reverses_the_energy_direction_on_screen(self):
        flipped = locator.parallel_projection(
            locator.camera_spec(self.frame, flipped=True), (160, 120)
        )
        start, end = self.frame.axis_endpoints(2)
        plain = self.projection.project(np.stack([start, end]))
        mirrored = flipped.project(np.stack([start, end]))
        # E 轴在屏幕上的走向整体反向。
        self.assertTrue(np.allclose(mirrored[1] - mirrored[0], -(plain[1] - plain[0]), atol=1e-6))

    def test_flip_keeps_the_data_and_frame_untouched(self):
        plain = locator.camera_spec(self.frame)
        flipped = locator.camera_spec(self.frame, flipped=True)
        np.testing.assert_allclose(flipped["focal_point"], plain["focal_point"])
        np.testing.assert_allclose(flipped["view_up"], -plain["view_up"])
        np.testing.assert_allclose(
            flipped["position"] - flipped["focal_point"],
            -(plain["position"] - plain["focal_point"]),
        )


class CroppedFramingTests(unittest.TestCase):
    """裁剪 / ROI 页的取景：按完整数据域，与父页 3D 视图的坐标轴盒同范围。"""

    def _scoped_frame(self):
        descriptor = DataScopeDescriptor("roi", (10, 12, 14, 3), (2, 7, 3, 9, 4, 11))
        values = np.zeros((6, 7, 8), dtype=np.float32)
        scoped = ScopedSpatialArray(values, descriptor)
        _small, frame = locator.prepare_locator_volume(scoped, max_axis=8)
        return frame

    def test_camera_centres_on_the_full_domain(self):
        frame = self._scoped_frame()
        camera = locator.camera_spec(frame)
        domain = frame.domain_corners()
        np.testing.assert_allclose(
            camera["focal_point"], (domain.min(axis=0) + domain.max(axis=0)) / 2.0
        )

    def test_cropped_volume_stays_inside_and_smaller_than_the_domain(self):
        frame = self._scoped_frame()
        projection = locator.parallel_projection(locator.camera_spec(frame), (160, 120))
        pixels = projection.project(frame.box_corners())
        self.assertTrue(np.all(pixels[:, 0] >= 0.0))
        self.assertTrue(np.all(pixels[:, 0] <= 160.0))
        self.assertTrue(np.all(pixels[:, 1] >= 0.0))
        self.assertTrue(np.all(pixels[:, 1] <= 120.0))
        domain_pixels = projection.project(frame.domain_corners())
        self.assertLess(float(np.ptp(pixels[:, 0])), float(np.ptp(domain_pixels[:, 0])))
        self.assertLess(float(np.ptp(pixels[:, 1])), float(np.ptp(domain_pixels[:, 1])))

    def test_plain_volume_framing_is_unchanged(self):
        volume = np.zeros((7, 5, 3), dtype=np.float32)
        _small, frame = locator.prepare_locator_volume(volume, max_axis=4)
        camera = locator.camera_spec(frame)
        corners = frame.box_corners()
        np.testing.assert_allclose(
            camera["focal_point"], (corners.min(axis=0) + corners.max(axis=0)) / 2.0
        )


class MiniRenderTests(unittest.TestCase):
    def test_offscreen_platform_returns_none(self):
        volume = np.random.default_rng(0).random((8, 8, 8), dtype=np.float32)
        small, frame = locator.prepare_locator_volume(volume, max_axis=4)
        previous = os.environ.get("QT_QPA_PLATFORM")
        os.environ["QT_QPA_PLATFORM"] = "offscreen"
        try:
            self.assertIsNone(locator.render_mini_volume(
                small, frame, levels_params=(0, 50, 100), opacity_mode="linear",
                cmap="magma", size_px=(64, 64),
            ))
        finally:
            if previous is None:
                os.environ.pop("QT_QPA_PLATFORM", None)
            else:
                os.environ["QT_QPA_PLATFORM"] = previous

    def test_empty_volume_returns_none(self):
        frame = locator.LocatorFrame(
            (0, 0, 0), (1.0, 1.0, 1.0), (0, 0, 0), (1, 1, 1), (1, 1, 1)
        )
        self.assertIsNone(locator.render_mini_volume(
            np.zeros((0, 0, 0), dtype=np.float32), frame, levels_params=(0, 50, 100),
            opacity_mode="linear", cmap="magma", size_px=(64, 64),
        ))


class TrackballTests(unittest.TestCase):
    """与主 3D 视图（VTK 轨迹球）同一套手感的 numpy 复刻。"""

    def test_drag_angles_scale_with_the_window_size(self):
        self.assertAlmostEqual(
            locator.trackball_drag_angles(10.0, 0.0, (200, 148))[0], -10.0
        )
        self.assertAlmostEqual(
            locator.trackball_drag_angles(10.0, 0.0, (400, 148))[0], -5.0
        )
        self.assertAlmostEqual(
            locator.trackball_drag_angles(0.0, 10.0, (200, 148))[1], -2000.0 / 148.0
        )
        self.assertAlmostEqual(
            locator.trackball_drag_angles(0.0, 10.0, (200, 296))[1], -2000.0 / 296.0
        )

    def test_default_orientation_keeps_energy_up(self):
        direction, up = locator.default_orientation()
        self.assertAlmostEqual(float(np.linalg.norm(direction)), 1.0)
        self.assertAlmostEqual(float(np.linalg.norm(up)), 1.0)
        self.assertAlmostEqual(float(direction @ up), 0.0, places=12)
        self.assertGreater(float(up[2]), 0.0)

    def test_rotation_keeps_up_orthogonal(self):
        direction, up = locator.default_orientation()
        for azimuth, elevation in ((-35.0, 12.0), (80.0, -40.0), (0.0, 179.0), (10.0, 3.0)):
            direction, up = locator.trackball_rotate(direction, up, azimuth, elevation)
            self.assertAlmostEqual(float(np.linalg.norm(direction)), 1.0)
            self.assertAlmostEqual(float(np.linalg.norm(up)), 1.0)
            self.assertAlmostEqual(float(direction @ up), 0.0, places=9)

    def test_elevation_is_not_clamped_and_reaches_the_far_side(self):
        start, up = locator.default_orientation()
        direction = start.copy()
        for _ in range(120):
            direction, up = locator.trackball_rotate(direction, up, 0.0, 1.5)
        self.assertLess(float(direction @ start), -0.999)

    def test_up_vector_stays_continuous_across_the_pole(self):
        direction, up = locator.default_orientation()
        previous = up.copy()
        for _ in range(200):
            direction, up = locator.trackball_rotate(direction, up, 0.0, 1.0)
            self.assertGreater(float(up @ previous), 0.99)
            previous = up.copy()

    def test_exact_pole_uses_a_perpendicular_up(self):
        direction = np.array([1.0, 0.0, 0.0])
        up = np.array([0.0, 0.0, 1.0])
        rotated, new_up = locator.trackball_rotate(direction, up, 0.0, 90.0)
        np.testing.assert_allclose(rotated, (0.0, 0.0, 1.0), atol=1e-12)
        self.assertAlmostEqual(float(np.linalg.norm(new_up)), 1.0)
        self.assertAlmostEqual(float(rotated @ new_up), 0.0, places=12)

    def test_roll_keeps_the_direction_and_turns_up_towards_right(self):
        direction, up = locator.default_orientation()
        rolled_direction, rolled_up = locator.trackball_roll(direction, up, 30.0)
        np.testing.assert_allclose(rolled_direction, direction, atol=1e-12)
        self.assertAlmostEqual(
            float(rolled_up @ up), np.cos(np.radians(30.0)), places=9
        )
        right = np.cross(-direction, up)
        self.assertGreater(float(rolled_up @ right), 0.0)

    def test_roll_angle_is_the_polar_change_around_the_center(self):
        center = (100.0, 74.0)
        self.assertAlmostEqual(
            locator.trackball_roll_angle((100, 74), (100, 84), center), 90.0
        )
        self.assertAlmostEqual(
            locator.trackball_roll_angle((60, 74), (61, 74), center), 0.0
        )
        self.assertAlmostEqual(
            locator.trackball_roll_angle((-40, 0), (40, 0), (0.0, 0.0)), 180.0
        )
        self.assertAlmostEqual(
            locator.trackball_roll_angle((40, 0), (-40, 0), (0.0, 0.0)), -180.0 + 360.0
        )

    def test_wheel_step_matches_the_measured_vtk_factor(self):
        self.assertAlmostEqual(locator.WHEEL_DOLLY_FACTOR, 1.21, places=12)
        self.assertAlmostEqual(locator.trackball_zoom(1.0, forward=True), 1.21, places=12)
        self.assertAlmostEqual(
            locator.trackball_zoom(1.0, forward=False), 1.0 / 1.21, places=12
        )

    def test_zoom_is_clamped(self):
        zoom = 1.0
        for _ in range(40):
            zoom = locator.trackball_zoom(zoom, forward=True)
        self.assertAlmostEqual(zoom, locator.MAX_ZOOM)
        for _ in range(40):
            zoom = locator.trackball_zoom(zoom, forward=False)
        self.assertAlmostEqual(zoom, locator.MIN_ZOOM)

    def test_zoom_scales_the_parallel_scale_but_not_the_distance(self):
        volume = np.zeros((6, 7, 8), dtype=np.float32)
        _small, frame = locator.prepare_locator_volume(volume, max_axis=4)
        direction, up = locator.default_orientation()
        plain = locator.camera_from_orientation(frame, direction, up)
        closer = locator.camera_from_orientation(frame, direction, up, zoom=2.0)
        np.testing.assert_allclose(closer["position"], plain["position"])
        np.testing.assert_allclose(closer["focal_point"], plain["focal_point"])
        self.assertAlmostEqual(
            plain["parallel_scale"] / closer["parallel_scale"], 2.0, places=9
        )

    def test_camera_spec_matches_the_orientation_builder(self):
        volume = np.zeros((6, 7, 8), dtype=np.float32)
        _small, frame = locator.prepare_locator_volume(volume, max_axis=4)
        direction, up = locator.default_orientation(azimuth=120.0, elevation=10.0)
        built = locator.camera_from_orientation(frame, direction, up)
        spec = locator.camera_spec(frame, azimuth=120.0, elevation=10.0)
        for name in ("position", "focal_point", "view_up", "parallel_scale"):
            np.testing.assert_allclose(spec[name], built[name], atol=1e-9)


class VtkParityTests(unittest.TestCase):
    """装有 VTK 时：numpy 复刻必须与真实 vtkCamera / 轨迹球交互器逐步一致。"""

    def setUp(self):
        try:
            import vtk
        except Exception:  # noqa: BLE001 - 没装 VTK 的环境跳过
            self.skipTest("未安装 VTK")
        self.vtk = vtk

    @staticmethod
    def _unit(vector):
        values = np.asarray(vector, dtype=np.float64)
        return values / float(np.linalg.norm(values))

    def _trackball(self, size):
        vtk = self.vtk

        class _FakeWindow(vtk.vtkRenderWindow):
            """只存尺寸、不真正渲染的窗口（不需要 OpenGL）。"""

            def Render(self):
                return None

        window = _FakeWindow()
        window.SetOffScreenRendering(1)
        window.SetSize(int(size[0]), int(size[1]))
        renderer = vtk.vtkRenderer()
        window.AddRenderer(renderer)
        interactor = vtk.vtkRenderWindowInteractor()
        interactor.SetRenderWindow(window)
        style = vtk.vtkInteractorStyleTrackballCamera()
        interactor.SetInteractorStyle(style)
        return interactor, style, renderer.GetActiveCamera()

    def test_rotate_and_roll_match_vtk_camera(self):
        rng = np.random.default_rng(7)
        for _ in range(40):
            direction = self._unit(rng.normal(size=3))
            up = self._unit(rng.normal(size=3))
            camera = self.vtk.vtkCamera()
            camera.SetPosition(*[float(v) for v in direction])
            camera.SetFocalPoint(0.0, 0.0, 0.0)
            camera.SetViewUp(*[float(v) for v in up])
            expected_direction, expected_up = direction.copy(), up.copy()
            for _step in range(6):
                azimuth = float(rng.uniform(-40.0, 40.0))
                elevation = float(rng.uniform(-40.0, 40.0))
                roll = float(rng.uniform(-60.0, 60.0))
                camera.Azimuth(azimuth)
                camera.Elevation(elevation)
                camera.OrthogonalizeViewUp()
                expected_direction, expected_up = locator.trackball_rotate(
                    expected_direction, expected_up, azimuth, elevation
                )
                np.testing.assert_allclose(
                    np.asarray(camera.GetPosition()), expected_direction, atol=1e-9
                )
                np.testing.assert_allclose(
                    np.asarray(camera.GetViewUp()), expected_up, atol=1e-9
                )
                camera.Roll(roll)
                expected_direction, expected_up = locator.trackball_roll(
                    expected_direction, expected_up, roll
                )
                np.testing.assert_allclose(
                    np.asarray(camera.GetPosition()), expected_direction, atol=1e-9
                )
                np.testing.assert_allclose(
                    np.asarray(camera.GetViewUp()), expected_up, atol=1e-9
                )

    @staticmethod
    def _to_display(point, size):
        """小图内的 Qt 坐标（y 向下）→ VTK 显示坐标（y 向上），与 QVTK 的换算一致。"""

        return (int(point[0]), int(size[1] - point[1] - 1))

    def _drive(self, interactor, style, points, size, ctrl=0):
        first = self._to_display(points[0], size)
        interactor.SetEventInformation(first[0], first[1], ctrl, 0, chr(0), 0, chr(0))
        interactor.SetEventPosition(*first)
        style.OnLeftButtonDown()
        for point in points[1:]:
            interactor.SetEventPosition(*self._to_display(point, size))
            style.OnMouseMove()
        style.OnLeftButtonUp()

    def test_left_drag_matches_the_real_trackball_style(self):
        size = (148, 148)
        interactor, style, camera = self._trackball(size)
        direction, up = locator.default_orientation()
        camera.SetPosition(*[float(v) for v in direction])
        camera.SetFocalPoint(0.0, 0.0, 0.0)
        camera.SetViewUp(*[float(v) for v in up])
        points = [(20, 30), (35, 44), (60, 100), (61, 100), (10, 140)]
        self._drive(interactor, style, points, size)
        expected_direction, expected_up = direction.copy(), up.copy()
        for before, after in zip(points, points[1:]):
            azimuth, elevation = locator.trackball_drag_angles(
                after[0] - before[0], -(after[1] - before[1]), size
            )
            expected_direction, expected_up = locator.trackball_rotate(
                expected_direction, expected_up, azimuth, elevation
            )
        np.testing.assert_allclose(
            np.asarray(camera.GetPosition()), expected_direction, atol=1e-9
        )
        np.testing.assert_allclose(
            np.asarray(camera.GetViewUp()), expected_up, atol=1e-9
        )

    def test_ctrl_left_drag_rolls_like_the_real_style(self):
        size = (148, 148)
        interactor, style, camera = self._trackball(size)
        direction, up = locator.default_orientation()
        camera.SetPosition(*[float(v) for v in direction])
        camera.SetFocalPoint(0.0, 0.0, 0.0)
        camera.SetViewUp(*[float(v) for v in up])
        points = [(30, 40), (60, 90), (100, 120), (120, 60)]
        self._drive(interactor, style, points, size, ctrl=1)
        center = (size[0] / 2.0, size[1] / 2.0)
        expected_direction, expected_up = direction.copy(), up.copy()
        for before, after in zip(points, points[1:]):
            angle = locator.trackball_roll_angle(
                self._to_display(before, size), self._to_display(after, size), center
            )
            expected_direction, expected_up = locator.trackball_roll(
                expected_direction, expected_up, angle
            )
        np.testing.assert_allclose(
            np.asarray(camera.GetPosition()), expected_direction, atol=1e-9
        )
        np.testing.assert_allclose(
            np.asarray(camera.GetViewUp()), expected_up, atol=1e-9
        )

    def test_wheel_matches_the_real_style(self):
        size = (148, 148)
        interactor, style, camera = self._trackball(size)
        camera.SetPosition(1.0, 1.0, 1.0)
        camera.SetFocalPoint(0.0, 0.0, 0.0)
        camera.SetViewUp(0.0, 0.0, 1.0)
        camera.SetParallelProjection(1)
        camera.SetParallelScale(1.0)
        interactor.SetEventPosition(74, 74)
        style.OnMouseWheelForward()
        self.assertAlmostEqual(
            float(camera.GetParallelScale()), 1.0 / locator.WHEEL_DOLLY_FACTOR, places=12
        )
        style.OnMouseWheelBackward()
        self.assertAlmostEqual(float(camera.GetParallelScale()), 1.0, places=12)


if __name__ == "__main__":
    unittest.main()
