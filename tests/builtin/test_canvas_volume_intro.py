# -*- coding: utf-8 -*-
"""`volume_intro` 泛化：ParticleCloud3D 逐体素 alpha 揭示通道（离屏 plotter，不绘制像素）。"""
from __future__ import annotations

import unittest

import numpy as np
import pyvista as pv
from vtkmodules.util.numpy_support import vtk_to_numpy

from bandscope.contracts.canvas import OverlayStyle, ParticleCloud3D
from bandscope.rendering.volume_intro import (
    COLOR_ARRAY,
    OVERLAY_NAME,
    VolumeIntroOverlay,
    particle_cloud_positions,
    particle_cloud_rgba,
)
from tests.support.environment import requires_opengl

CUBE_VERTICES = 8


def make_cloud(
    cloud_id="swarm",
    itype=int,
    count=8,
    *,
    scalars=True,
    alpha=True,
    landing=False,
    shape="cube",
    style=None,
    size=1.0,
):
    rng = np.random.default_rng(9)
    positions = rng.normal(size=(count, 3)).astype(np.float32)
    kwargs = {
        "id": cloud_id,
        "positions": positions,
        "size": size,
        "shape": shape,
    }
    if scalars:
        kwargs["scalars"] = np.linspace(0.0, 1.0, count).astype(np.float32)
    if alpha:
        kwargs["alpha"] = np.linspace(0.0, 1.0, count).astype(np.float32)
    if landing:
        kwargs["landing"] = (positions + 0.5).astype(np.float32)
    if style is not None:
        kwargs["style"] = style
    return ParticleCloud3D(**kwargs)


class ParticleCloudHelperTests(unittest.TestCase):
    def test_rgba_uses_colormap_scalars_and_per_voxel_alpha(self):
        rng = np.random.default_rng(1)
        positions = rng.normal(size=(5, 3)).astype(np.float32)
        scalars = np.linspace(0.0, 1.0, 5).astype(np.float32)
        alpha = np.array([0.0, 0.25, 0.5, 0.75, 1.0], dtype=np.float32)
        cloud = ParticleCloud3D(
            "c",
            positions,
            scalars=scalars,
            alpha=alpha,
            style=OverlayStyle(color="#123456", alpha=0.8),
        )
        rgba = particle_cloud_rgba(cloud, cmap="magma")
        self.assertEqual(rgba.dtype, np.float32)
        self.assertEqual(rgba.shape, (5, 4))
        expected_rgb = np.asarray(
            __import__("matplotlib").colormaps["magma"](scalars)
        )[:, :3]
        np.testing.assert_allclose(rgba[:, :3], expected_rgb, atol=2e-2)
        np.testing.assert_allclose(rgba[:, 3], alpha * 0.8, atol=1e-6)
        # 无标量时使用样式颜色；逐粒子 alpha 仍生效。
        styled = ParticleCloud3D(
            "s", positions, alpha=alpha, style=OverlayStyle(color="#00ff00", alpha=1.0)
        )
        styled_rgba = particle_cloud_rgba(styled)
        np.testing.assert_allclose(styled_rgba[:, 0], 0.0, atol=1e-6)
        np.testing.assert_allclose(styled_rgba[:, 1], 1.0, atol=1e-6)
        np.testing.assert_allclose(styled_rgba[:, 2], 0.0, atol=1e-6)
        np.testing.assert_allclose(styled_rgba[:, 3], alpha, atol=1e-6)
        # 缺省 alpha 全为 1（乘 style.alpha）。
        default_alpha = ParticleCloud3D(
            "d", positions, style=OverlayStyle(color="#ffffff", alpha=0.5)
        )
        np.testing.assert_allclose(particle_cloud_rgba(default_alpha)[:, 3], 0.5, atol=1e-6)

    def test_positions_interpolate_to_landing_with_progress(self):
        positions = np.arange(12, dtype=np.float32).reshape(4, 3)
        landing = positions + 10.0
        cloud = ParticleCloud3D("m", positions, landing=landing)
        np.testing.assert_allclose(particle_cloud_positions(cloud), positions)
        np.testing.assert_allclose(
            particle_cloud_positions(cloud, progress=0.25), positions + 2.5
        )
        np.testing.assert_allclose(
            particle_cloud_positions(cloud, progress=1.0), landing
        )
        with self.assertRaises(ValueError):
            particle_cloud_positions(cloud, progress=float("nan"))

    def test_validation_errors(self):
        positions = np.zeros((4, 3), dtype=np.float32)
        for cloud in (
            ParticleCloud3D("bad", np.zeros((4, 2))),
            ParticleCloud3D("bad", positions, landing=np.zeros((3, 3))),
        ):
            with self.assertRaises(ValueError):
                particle_cloud_positions(cloud)
        for cloud in (
            ParticleCloud3D("bad", np.zeros((4, 2))),
            ParticleCloud3D("bad", positions, scalars=np.zeros((3,))),
            ParticleCloud3D("bad", positions, alpha=np.zeros((3,))),
        ):
            with self.assertRaises(ValueError):
                particle_cloud_rgba(cloud)
        # 非法尺寸在 show_particle_cloud 入口拒绝（见叠加层用例）。


@requires_opengl
class VolumeIntroParticleCloudTests(unittest.TestCase):
    def setUp(self):
        self.plotter = pv.Plotter(off_screen=True, window_size=(32, 32))
        self.addCleanup(self.plotter.close)
        self.overlay = VolumeIntroOverlay(self.plotter, base_size=2.0)

    def actor_name(self, cloud_id):
        return f"particle_cloud:{cloud_id}"

    def mesh(self, name):
        return self.plotter.actors[name].GetMapper().dataset

    def vertices(self, name):
        return vtk_to_numpy(self.mesh(name).GetPoints().GetData())

    def colors(self, name):
        return vtk_to_numpy(self.mesh(name).GetPointData().GetArray(COLOR_ARRAY))

    def test_cube_cloud_writes_per_particle_alpha_into_rgba_buffer(self):
        cloud = make_cloud("swarm-1")
        self.overlay.show_particle_cloud(cloud, render=False)
        name = self.actor_name("swarm-1")
        self.assertIn(name, self.plotter.actors)
        mesh = self.mesh(name)
        self.assertEqual(mesh.GetNumberOfPoints(), 8 * CUBE_VERTICES)
        self.assertEqual(mesh.GetNumberOfCells(), 8 * 6)
        expected = particle_cloud_rgba(cloud, cmap="magma")
        colors = self.colors(name).reshape(8, CUBE_VERTICES, 4)
        # 同一粒子的 8 个立方体顶点共享 RGBA。
        np.testing.assert_allclose(colors[:, 0, :], expected, atol=1e-6)
        for vertex in range(1, CUBE_VERTICES):
            np.testing.assert_allclose(colors[:, vertex, :], expected, atol=1e-6)
        # 逐体素 alpha 写入 RGBA 通道。
        np.testing.assert_allclose(
            colors[:, 0, 3], np.linspace(0.0, 1.0, 8), atol=1e-6
        )
        # 显式揭示掩码：前半透明、后半可见，互不串色。
        positions = np.asarray(cloud.positions)
        reveal = ParticleCloud3D(
            "reveal",
            positions,
            alpha=np.array([0, 0, 0, 0, 1, 1, 1, 1], dtype=np.float32),
            size=1.0,
            shape="cube",
        )
        self.overlay.show_particle_cloud(reveal, render=False)
        reveal_name = self.actor_name("reveal")
        reveal_colors = self.colors(reveal_name).reshape(8, CUBE_VERTICES, 4)
        np.testing.assert_allclose(reveal_colors[:4, :, 3], 0.0, atol=1e-6)
        np.testing.assert_allclose(reveal_colors[4:, :, 3], 1.0, atol=1e-6)
        cubes = self.vertices(name).reshape(8, CUBE_VERTICES, 3)
        np.testing.assert_allclose(
            cubes.mean(axis=1), np.asarray(cloud.positions), atol=1e-5
        )
        self.assertTrue(self.overlay.active)

    def test_progress_morphs_positions_towards_landing(self):
        cloud = make_cloud("morph", landing=True)
        self.overlay.show_particle_cloud(cloud, render=False, progress=0.25)
        name = self.actor_name("morph")
        cubes = self.vertices(name).reshape(8, CUBE_VERTICES, 3)
        expected_positions = np.asarray(cloud.positions) + 0.25 * (
            np.asarray(cloud.landing) - np.asarray(cloud.positions)
        )
        np.testing.assert_allclose(cubes.mean(axis=1), expected_positions, atol=1e-5)
        self.overlay.show_particle_cloud(cloud, render=False, progress=1.0)
        cubes = self.vertices(name).reshape(8, CUBE_VERTICES, 3)
        np.testing.assert_allclose(
            cubes.mean(axis=1), np.asarray(cloud.landing), atol=1e-5
        )
        # 同槽复用同一网格。
        self.assertIs(self.mesh(name), self.mesh(name))

    def test_point_shape_and_multiple_named_slots(self):
        cloud_a = make_cloud("a", shape="point", scalars=False)
        cloud_b = make_cloud("b", shape="point", scalars=False)
        self.overlay.show_particle_cloud(cloud_a, render=False)
        self.overlay.show_particle_cloud(cloud_b, render=False)
        name_a = self.actor_name("a")
        name_b = self.actor_name("b")
        self.assertIn(name_a, self.plotter.actors)
        self.assertIn(name_b, self.plotter.actors)
        self.assertEqual(self.mesh(name_a).GetNumberOfPoints(), 8)
        self.assertEqual(self.mesh(name_b).GetNumberOfPoints(), 8)
        self.overlay.clear(render=False, name=name_a)
        self.assertNotIn(name_a, self.plotter.actors)
        self.assertIn(name_b, self.plotter.actors)
        self.assertTrue(self.overlay.active)
        self.overlay.clear(render=False)
        self.assertNotIn(name_b, self.plotter.actors)
        self.assertFalse(self.overlay.active)

    def test_empty_cloud_clears_its_slot_and_custom_name_is_supported(self):
        cloud = make_cloud("empty-me")
        self.overlay.show_particle_cloud(cloud, render=False, name="custom-slot")
        self.assertIn("custom-slot", self.plotter.actors)
        empty = ParticleCloud3D("empty-me", np.zeros((0, 3), dtype=np.float32))
        self.overlay.show_particle_cloud(empty, render=False, name="custom-slot")
        self.assertNotIn("custom-slot", self.plotter.actors)
        self.assertFalse(self.overlay.active)

    def test_invalid_size_and_shape_are_rejected_by_overlay(self):
        cloud = make_cloud("bad-size", size=0.0)
        with self.assertRaises(ValueError):
            self.overlay.show_particle_cloud(cloud, render=False)
        self.assertNotIn(self.actor_name("bad-size"), self.plotter.actors)

    def test_existing_show_and_named_slot_behaviour_still_works(self):
        rng = np.random.default_rng(4)
        positions = rng.normal(size=(6, 3)).astype(np.float32)
        rgba = np.ones((6, 4), dtype=np.float32)
        rgba[:, 0] = 0.5
        self.overlay.show(positions, rgba, total=6, render=False)
        self.assertIn(OVERLAY_NAME, self.plotter.actors)
        mesh = self.mesh(OVERLAY_NAME)
        self.assertEqual(mesh.GetNumberOfPoints(), 6 * CUBE_VERTICES)
        self.assertEqual(mesh.GetNumberOfCells(), 6 * 6)
        self.overlay.clear(render=False)
        self.assertNotIn(OVERLAY_NAME, self.plotter.actors)
        self.assertFalse(self.overlay.active)


if __name__ == "__main__":
    unittest.main()
