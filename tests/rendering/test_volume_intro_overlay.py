# -*- coding: utf-8 -*-
"""入场叠加层：网格按本次入场的粒子总数建一次，在场粒子变少时不再重建。

用离屏 plotter 走真实的 VolumeIntroOverlay：只建网格与 actor，不绘制像素。
"""
import unittest

import numpy as np
import pyvista as pv
from vtkmodules.util.numpy_support import vtk_to_numpy

from bandscope.rendering.volume_intro import (
    COLOR_ARRAY,
    EXIT_OVERLAY_NAME,
    MAX_CUBE_POINTS,
    OVERLAY_NAME,
    VolumeIntroOverlay,
)

BASE_SIZE = 2.0
CUBE_VERTICES = 8


def positions(count, seed=3):
    rng = np.random.default_rng(seed)
    return rng.normal(size=(int(count), 3)).astype(np.float32)


def rgba(count, alpha=1.0):
    values = np.zeros((int(count), 4), dtype=np.float32)
    values[:, 0] = 0.5
    values[:, 3] = float(alpha)
    return values


class OverlayTestCase(unittest.TestCase):
    def setUp(self):
        self.plotter = pv.Plotter(off_screen=True, window_size=(32, 32))
        self.addCleanup(self.plotter.close)
        self.overlay = VolumeIntroOverlay(self.plotter, base_size=BASE_SIZE)

    def mesh(self):
        # PyVista 0.49 起 add_mesh 把数据接在算法链上，渲染前 mapper.GetInput()
        # 仍是空的（算法尚未 Update）；mapper.dataset 才是实际网格，两个版本一致。
        return self.plotter.actors[OVERLAY_NAME].GetMapper().dataset

    def vertices(self):
        return vtk_to_numpy(self.mesh().GetPoints().GetData())

    def colors(self):
        return vtk_to_numpy(self.mesh().GetPointData().GetArray(COLOR_ARRAY))


class ShapeTests(OverlayTestCase):
    def test_small_totals_draw_cubes_at_the_voxel_size(self):
        points = positions(10)
        self.overlay.show(points, rgba(10), total=10, render=False)
        mesh = self.mesh()
        self.assertEqual(mesh.GetNumberOfPoints(), 10 * CUBE_VERTICES)
        self.assertEqual(mesh.GetNumberOfCells(), 10 * 6)
        cubes = self.vertices().reshape(10, CUBE_VERTICES, 3)
        # 每个立方体以粒子为中心，边长是体素边长乘插件给的尺寸。
        np.testing.assert_allclose(cubes[0].mean(axis=0), points[0], atol=1e-5)
        self.assertAlmostEqual(float(np.ptp(cubes[0][:, 0])), BASE_SIZE, places=5)
        self.assertTrue(self.overlay.active)

    def test_totals_above_the_cube_limit_draw_point_sprites(self):
        count = MAX_CUBE_POINTS + 1
        self.overlay.show(positions(count), rgba(count), total=count, render=False)
        mesh = self.mesh()
        self.assertEqual(mesh.GetNumberOfPoints(), count)
        self.assertEqual(mesh.GetNumberOfCells(), count)

    def test_shape_follows_the_total_not_the_alive_count(self):
        total = MAX_CUBE_POINTS + 1000
        self.overlay.show(positions(total), rgba(total), total=total, render=False)
        mesh = self.mesh()
        # 落位淡出：在场粒子跌破立方体上限，形状仍然是点精灵，不翻成立方体。
        alive = MAX_CUBE_POINTS - 1000
        self.overlay.show(positions(alive, seed=4), rgba(alive), total=total, render=False)
        self.assertIs(self.mesh(), mesh)
        self.assertEqual(mesh.GetNumberOfPoints(), total)
        self.assertEqual(mesh.GetNumberOfCells(), total)


class CapacityTests(OverlayTestCase):
    def test_fewer_alive_particles_reuse_the_mesh_and_hide_the_rest(self):
        points = positions(10)
        self.overlay.show(points, rgba(10), total=10, render=False)
        mesh = self.mesh()
        actor = self.plotter.actors[OVERLAY_NAME]
        self.overlay.show(points[:4], rgba(4), total=10, render=False)
        # 网格与 actor 都没换：只改写了缓冲。
        self.assertIs(self.mesh(), mesh)
        self.assertIs(self.plotter.actors[OVERLAY_NAME], actor)
        self.assertEqual(mesh.GetNumberOfPoints(), 10 * CUBE_VERTICES)
        cubes = self.vertices().reshape(10, CUBE_VERTICES, 3)
        shades = self.colors().reshape(10, CUBE_VERTICES, 4)
        np.testing.assert_allclose(cubes[:4].mean(axis=1), points[:4], atol=1e-5)
        np.testing.assert_allclose(shades[:4, 0, :], rgba(4), atol=1e-6)
        self.assertTrue(np.all(shades[:4] == shades[:4, :1]))
        # 已经淡出的粒子折叠成一个点、颜色全透明：不会出现在画面上。
        self.assertTrue(np.all(cubes[4:] == cubes[4:, :1]))
        self.assertTrue(np.all(shades[4:] == 0.0))

    def test_growing_count_rebuilds_the_mesh(self):
        self.overlay.show(positions(10), rgba(10), total=10, render=False)
        first = self.mesh()
        self.overlay.show(positions(20), rgba(20), total=20, render=False)
        second = self.mesh()
        self.assertIsNot(second, first)
        self.assertEqual(second.GetNumberOfPoints(), 20 * CUBE_VERTICES)

    def test_more_points_than_declared_total_grow_capacity(self):
        self.overlay.show(positions(10), rgba(10), total=5, render=False)
        self.assertEqual(self.mesh().GetNumberOfPoints(), 10 * CUBE_VERTICES)

    def test_clear_forgets_the_capacity(self):
        self.overlay.show(positions(10), rgba(10), total=10, render=False)
        self.overlay.clear()
        self.assertFalse(self.overlay.active)
        self.assertNotIn(OVERLAY_NAME, self.plotter.actors)
        self.overlay.show(positions(5), rgba(5), total=5, render=False)
        self.assertEqual(self.mesh().GetNumberOfPoints(), 5 * CUBE_VERTICES)

    def test_empty_or_mismatched_points_are_refused(self):
        with self.assertRaises(ValueError):
            self.overlay.show(np.zeros((0, 3), dtype=np.float32), rgba(0), render=False)
        with self.assertRaises(ValueError):
            self.overlay.show(positions(3), rgba(2), render=False)


class MultiSlotTests(OverlayTestCase):
    """双向过渡：退场粒子与吸回粒子同画布共存，各用一套命名槽。"""

    def mesh_for(self, name):
        return self.plotter.actors[name].GetMapper().dataset

    def centres_for(self, name, count):
        vertices = vtk_to_numpy(self.mesh_for(name).GetPoints().GetData())
        return vertices.reshape(int(count), CUBE_VERTICES, 3).mean(axis=1)

    def test_two_named_slots_coexist_without_overwriting_each_other(self):
        default_points = positions(6, seed=1)
        exit_points = positions(4, seed=2)
        self.overlay.show(default_points, rgba(6), total=6, render=False)
        self.overlay.show(
            exit_points, rgba(4, alpha=0.5), total=4, render=False,
            name=EXIT_OVERLAY_NAME,
        )

        self.assertIn(OVERLAY_NAME, self.plotter.actors)
        self.assertIn(EXIT_OVERLAY_NAME, self.plotter.actors)
        self.assertEqual(self.mesh_for(OVERLAY_NAME).GetNumberOfPoints(), 6 * CUBE_VERTICES)
        self.assertEqual(
            self.mesh_for(EXIT_OVERLAY_NAME).GetNumberOfPoints(), 4 * CUBE_VERTICES
        )
        # 第二槽没有改写默认槽的顶点：两套粒子各在各的位置上。
        np.testing.assert_allclose(
            self.centres_for(OVERLAY_NAME, 6), default_points, atol=1e-5
        )
        np.testing.assert_allclose(
            self.centres_for(EXIT_OVERLAY_NAME, 4), exit_points, atol=1e-5
        )
        self.assertTrue(self.overlay.active)

    def test_clear_removes_every_slot(self):
        self.overlay.show(positions(6), rgba(6), total=6, render=False)
        self.overlay.show(
            positions(4, seed=2), rgba(4), total=4, render=False,
            name=EXIT_OVERLAY_NAME,
        )
        self.overlay.clear()
        self.assertNotIn(OVERLAY_NAME, self.plotter.actors)
        self.assertNotIn(EXIT_OVERLAY_NAME, self.plotter.actors)
        self.assertFalse(self.overlay.active)

    def test_clearing_one_slot_keeps_the_other_and_its_actor(self):
        self.overlay.show(positions(6), rgba(6), total=6, render=False)
        self.overlay.show(
            positions(4, seed=2), rgba(4), total=4, render=False,
            name=EXIT_OVERLAY_NAME,
        )
        default_actor = self.plotter.actors[OVERLAY_NAME]
        self.overlay.clear(name=EXIT_OVERLAY_NAME)
        self.assertNotIn(EXIT_OVERLAY_NAME, self.plotter.actors)
        self.assertIn(OVERLAY_NAME, self.plotter.actors)
        self.assertIs(self.plotter.actors[OVERLAY_NAME], default_actor)
        self.assertTrue(self.overlay.active)

        # 退场槽单独重建时默认槽的网格与 actor 都不换。
        default_mesh = self.mesh_for(OVERLAY_NAME)
        self.overlay.show(
            positions(2, seed=5), rgba(2), total=2, render=False,
            name=EXIT_OVERLAY_NAME,
        )
        self.assertIs(self.plotter.actors[OVERLAY_NAME], default_actor)
        self.assertIs(self.mesh_for(OVERLAY_NAME), default_mesh)
        self.assertEqual(
            self.mesh_for(EXIT_OVERLAY_NAME).GetNumberOfPoints(), 2 * CUBE_VERTICES
        )

    def test_base_size_can_change_at_runtime(self):
        self.overlay.base_size = 4.0
        self.overlay.show(positions(3), rgba(3), total=3, render=False)
        cubes = self.vertices().reshape(3, CUBE_VERTICES, 3)
        self.assertAlmostEqual(float(np.ptp(cubes[0][:, 0])), 4.0, places=5)


if __name__ == "__main__":
    unittest.main()
