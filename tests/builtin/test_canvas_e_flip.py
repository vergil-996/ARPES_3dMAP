# -*- coding: utf-8 -*-
"""3D 「图像翻转」(``e_flipped``) 回归（G3-008）。

- 翻转只改变相机视角，体素 / 原始坐标 / 轴数组 / 选区保持不动；
- 每次状态变化只施加一次 180° 相机仰角过渡，两次翻转回到用户原姿态；
- 继承父视图相机时不重复翻转；
- 页面参数 ``e_flipped`` 经既有页面参数 → 渲染模型 → 3D 渲染面路径送达。
"""
from __future__ import annotations

import math
import os
import unittest
from dataclasses import replace
from typing import Any

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtWidgets import QWidget

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
from bandscope.contracts.services import CORE_CANVAS, CORE_DATA, CORE_WORKSPACE
from bandscope.core.camera_pose import pose_from_vectors
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakeViewController,
    ensure_app,
    install_harness_extension_owners,
    make_page,
    make_volume_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


# --------------------------------------------------------------------------- 相机 / 渲染替身


def _rotate(vector, axis, angle_deg):
    angle = math.radians(float(angle_deg))
    axis = np.asarray(axis, dtype=np.float64)
    value = np.asarray(vector, dtype=np.float64)
    return (
        value * math.cos(angle)
        + np.cross(axis, value) * math.sin(angle)
        + axis * float(np.dot(axis, value)) * (1.0 - math.cos(angle))
    )


class _FlipCamera:
    """支持 VTK 风格 Elevation / OrthogonalizeViewUp 的离屏相机替身。"""

    def __init__(self) -> None:
        self.focal_point = (2.5, 2.0, 1.5)
        self.position = (2.5, 2.0, 11.5)
        self.up = (0.0, 1.0, 0.0)
        self.elevations = []
        self.orthogonalize_calls = 0
        self.parallel_projection = False
        self.parallel_scale = 1.0

    @property
    def distance(self):
        offset = np.asarray(self.position, dtype=np.float64) - np.asarray(
            self.focal_point, dtype=np.float64
        )
        return float(np.linalg.norm(offset))

    def _orthogonalize_up(self) -> None:
        focal = np.asarray(self.focal_point, dtype=np.float64)
        offset = np.asarray(self.position, dtype=np.float64) - focal
        length = float(np.linalg.norm(offset))
        if length <= 1e-12:
            return
        view_dir = -offset / length
        up = np.asarray(self.up, dtype=np.float64)
        projected = up - float(np.dot(up, view_dir)) * view_dir
        norm = float(np.linalg.norm(projected))
        if norm > 1e-12:
            self.up = tuple((projected / norm).tolist())

    def Elevation(self, angle):  # noqa: N802 - VTK 命名
        self.elevations.append(float(angle))
        focal = np.asarray(self.focal_point, dtype=np.float64)
        offset = np.asarray(self.position, dtype=np.float64) - focal
        length = float(np.linalg.norm(offset))
        if length <= 1e-12:
            return
        view_dir = -offset / length
        up = np.asarray(self.up, dtype=np.float64)
        right = np.cross(view_dir, up)
        right_length = float(np.linalg.norm(right))
        if right_length <= 1e-12:
            return
        right = right / right_length
        self.position = tuple((focal + _rotate(offset, right, angle)).tolist())
        self.up = tuple(_rotate(up, right, angle).tolist())

    def OrthogonalizeViewUp(self):  # noqa: N802 - VTK 命名
        self.orthogonalize_calls += 1
        self._orthogonalize_up()

    def GetParallelProjection(self):  # noqa: N802
        return bool(self.parallel_projection)

    def GetParallelScale(self):  # noqa: N802
        return float(self.parallel_scale)

    def SetParallelProjection(self, flag):  # noqa: N802
        self.parallel_projection = bool(flag)

    def SetParallelScale(self, scale):  # noqa: N802
        self.parallel_scale = float(scale)


class _FlipRenderer:
    def __init__(self) -> None:
        self.clipping_calls = 0

    def ResetCameraClippingRange(self):  # noqa: N802 - VTK 命名
        self.clipping_calls += 1


class _FlipPlotter:
    def __init__(self) -> None:
        self.camera = _FlipCamera()
        self.renderer = _FlipRenderer()
        self.render_calls = 0
        self.reset_camera_calls = 0

    def reset_camera(self):
        self.reset_camera_calls += 1
        camera = self.camera
        focal = tuple(float(v) for v in camera.focal_point)
        distance = camera.distance if camera.distance > 0.0 else 10.0
        camera.position = (focal[0], focal[1], focal[2] + distance)
        camera.up = (0.0, 1.0, 0.0)

    def render(self):
        self.render_calls += 1


class _FlipSession:
    def __init__(self) -> None:
        self.calls = []

    def render(self, data, levels, opac_mode, **kwargs):
        self.calls.append((np.asarray(data).shape, dict(kwargs)))


def _enable_native(surface: BuiltinSurface3D):
    session = _FlipSession()
    plotter = _FlipPlotter()
    surface.native_backend = True
    surface.volume_session = session
    surface.plotter = plotter
    return session, plotter


def _flipped_snapshot(snapshot, flipped: bool = True):
    axes = tuple(
        replace(
            axis,
            is_flipped_display=bool(flipped and str(getattr(axis, "role", "")).upper() == "E"),
        )
        for axis in snapshot.axes
    )
    return replace(snapshot, e_flipped=bool(flipped), axes=axes)


def _with_camera_pose(snapshot, pose):
    metadata = dict(getattr(snapshot, "metadata", None) or {})
    metadata["camera_pose"] = dict(pose)
    return replace(snapshot, metadata=metadata)


def _camera_pose(plotter):
    camera = plotter.camera
    return pose_from_vectors(camera.position, camera.focal_point, camera.up)


class BuiltinSurface3DFlipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def _surface(self, page_id="p-flip", snapshot=None, shape=(6, 5, 4)):
        surface = BuiltinSurface3D(view_id=f"v-{page_id}")
        self.addCleanup(surface.dispose)
        surface.set_page_context(page_id)
        _session, plotter = _enable_native(surface)
        base = snapshot if snapshot is not None else make_volume_snapshot(shape=shape)
        surface.set_render_model(base)
        return surface, plotter, base

    def test_volume_drag_uses_delta_and_commit_clears_actor_transform(self):
        from unittest.mock import Mock, patch

        surface, _, base = self._surface()
        session = surface.volume_session
        session.active = True
        session.volume = actor = Mock()
        actor.GetOrigin.return_value = (0, 0, 0)
        actor.GetOrientation.return_value = (0, 0, 0)
        session.grid = Mock()
        session.grid.GetCenter.return_value = (20, 15, 10)
        surface.rotation_deg = 17.0
        count = len(session.calls)
        with patch("bandscope.rendering.render_core.configure_volume_quality"):
            self.assertTrue(surface.preview_volume_rotation(21))
            self.assertTrue(surface.preview_volume_rotation(42))
        actor.SetOrigin.assert_called_with(20, 15, 10)
        actor.SetOrientation.assert_called_with(0, 0, 25)
        self.assertEqual(len(session.calls), count)
        surface.set_render_model(base)
        actor.SetOrientation.assert_called_with(0, 0, 0)
        actor.SetOrigin.assert_called_with(0, 0, 0)
        self.assertEqual(len(session.calls), count + 1)

    def test_flip_keeps_voxels_coordinates_axes_and_selections_untouched(self):
        surface, plotter, base = self._surface(page_id="p-voxels")
        selection = ("selection", {"bounds": (0, 1, 0, 1, 0, 1)})
        surface.set_overlay_items((selection,))
        volume_before = np.asarray(surface.geometry.volume, dtype=np.float32).copy()
        array_before = np.asarray(base.array).copy()
        e_values_before = np.asarray(base.axes[2].values).copy()
        coords_before = {
            role: np.asarray(values).copy()
            for role, values in surface._render_context_for(base.array.shape)[
                "core_coords"
            ].items()
        }
        elevations_before = list(plotter.camera.elevations)
        ortho_before = plotter.camera.orthogonalize_calls
        clipping_before = plotter.renderer.clipping_calls
        render_before = plotter.render_calls
        session_before = len(surface.volume_session.calls)

        flipped = _flipped_snapshot(base, True)
        surface.set_render_model(flipped)

        self.assertTrue(surface._e_flip_applied)
        self.assertEqual(plotter.camera.elevations, elevations_before + [180.0])
        self.assertEqual(plotter.camera.orthogonalize_calls, ortho_before + 1)
        self.assertGreater(plotter.renderer.clipping_calls, clipping_before)
        self.assertEqual(plotter.render_calls, render_before + 1)
        self.assertEqual(len(surface.volume_session.calls), session_before + 1)

        np.testing.assert_array_equal(np.asarray(surface._snapshot.array), array_before)
        np.testing.assert_array_equal(surface.geometry.volume, volume_before)
        np.testing.assert_array_equal(
            np.asarray(surface._snapshot.axes[2].values), e_values_before
        )
        self.assertTrue(surface._snapshot.e_flipped)
        self.assertEqual(surface.rotation_deg, 0.0)
        self.assertEqual(surface.overlay_items, (selection,))

        coords_after = surface._render_context_for(base.array.shape)["core_coords"]
        for role, values in coords_before.items():
            np.testing.assert_array_equal(np.asarray(coords_after[role]), values)

    def test_elevation_applied_once_per_transition_and_two_flips_restore_pose(self):
        surface, plotter, base = self._surface(page_id="p-transition")
        original_position = tuple(float(v) for v in plotter.camera.position)
        original_up = tuple(float(v) for v in plotter.camera.up)
        original_focal = tuple(float(v) for v in plotter.camera.focal_point)
        self.assertEqual(plotter.camera.elevations, [])
        ortho_before = plotter.camera.orthogonalize_calls
        render_before = plotter.render_calls

        # 第一次翻转：施加一次 180° 仰角过渡，只重绘一帧。
        surface.set_render_model(_flipped_snapshot(base, True))
        self.assertTrue(surface._e_flip_applied)
        self.assertEqual(plotter.camera.elevations, [180.0])
        self.assertEqual(plotter.camera.orthogonalize_calls, ortho_before + 1)
        self.assertEqual(plotter.render_calls, render_before + 1)
        flipped_position = tuple(float(v) for v in plotter.camera.position)
        self.assertFalse(np.allclose(flipped_position, original_position))

        # 同一状态再次渲染：不重复翻转。
        surface.set_render_model(_flipped_snapshot(base, True))
        self.assertEqual(plotter.camera.elevations, [180.0])
        self.assertEqual(plotter.camera.orthogonalize_calls, ortho_before + 1)
        self.assertEqual(plotter.render_calls, render_before + 2)
        surface.refresh_axis_titles()
        self.assertEqual(plotter.camera.elevations, [180.0])
        self.assertTrue(surface._e_flip_applied)

        # 第二次翻转：回到原姿态。
        surface.set_render_model(_flipped_snapshot(base, False))
        self.assertFalse(surface._e_flip_applied)
        self.assertEqual(plotter.camera.elevations, [180.0, 180.0])
        self.assertEqual(plotter.camera.orthogonalize_calls, ortho_before + 2)
        np.testing.assert_allclose(plotter.camera.position, original_position, atol=1e-6)
        np.testing.assert_allclose(plotter.camera.up, original_up, atol=1e-6)
        np.testing.assert_allclose(plotter.camera.focal_point, original_focal, atol=1e-6)

    def test_stored_camera_pose_survives_flip_and_is_restored(self):
        pose = {"azimuth": 120.0, "elevation": 30.0, "roll": 15.0, "distance": 12.0}
        snapshot = _with_camera_pose(make_volume_snapshot(shape=(6, 5, 4)), pose)
        surface, plotter, base = self._surface(page_id="p-stored", snapshot=snapshot)
        initial = _camera_pose(plotter)
        self.assertAlmostEqual(initial.azimuth % 360.0, 120.0, places=4)
        self.assertAlmostEqual(initial.elevation, 30.0, places=4)
        original_position = tuple(float(v) for v in plotter.camera.position)
        original_up = tuple(float(v) for v in plotter.camera.up)

        surface.set_render_model(_flipped_snapshot(base, True))
        self.assertTrue(surface._e_flip_applied)
        self.assertEqual(plotter.camera.elevations, [180.0])
        flipped_position = tuple(float(v) for v in plotter.camera.position)
        flipped_up = tuple(float(v) for v in plotter.camera.up)

        # 翻转生效期间的同页普通刷新（元数据里的 camera_pose 未变）不得把
        # 保存位姿覆盖回翻转前，也不得再次翻转。
        metadata = dict(base.metadata or {})
        metadata["colormap"] = "viridis"
        metadata["camera_pose"] = dict(pose)
        refreshed = replace(_flipped_snapshot(base, True), metadata=metadata)
        surface.set_render_model(refreshed)
        self.assertEqual(plotter.camera.elevations, [180.0])
        self.assertTrue(surface._e_flip_applied)
        np.testing.assert_allclose(plotter.camera.position, flipped_position, atol=1e-6)
        np.testing.assert_allclose(plotter.camera.up, flipped_up, atol=1e-6)

        # 翻转回去：用户原姿态恢复。
        surface.set_render_model(_flipped_snapshot(base, False))
        self.assertFalse(surface._e_flip_applied)
        self.assertEqual(plotter.camera.elevations, [180.0, 180.0])
        np.testing.assert_allclose(plotter.camera.position, original_position, atol=1e-6)
        np.testing.assert_allclose(plotter.camera.up, original_up, atol=1e-6)
        restored = _camera_pose(plotter)
        self.assertAlmostEqual(restored.azimuth % 360.0, 120.0, places=4)
        self.assertAlmostEqual(restored.elevation, 30.0, places=4)

    def test_inherited_camera_with_e_flip_applied_does_not_flip_again(self):
        parent = BuiltinSurface3D(view_id="v-parent")
        self.addCleanup(parent.dispose)
        parent.set_page_context("p-parent")
        _session, parent_plotter = _enable_native(parent)
        base = make_volume_snapshot(shape=(6, 5, 4))
        parent.set_render_model(base)
        parent.set_render_model(_flipped_snapshot(base, True))
        self.assertTrue(parent._e_flip_applied)
        self.assertEqual(parent_plotter.camera.elevations, [180.0])
        inherited = parent.camera_snapshot()
        self.assertIsNotNone(inherited)
        self.assertIs(inherited.get("e_flip_applied"), True)

        child = BuiltinSurface3D(view_id="v-child")
        self.addCleanup(child.dispose)
        child.set_page_context("p-child")
        _child_session, child_plotter = _enable_native(child)
        child.set_inherit_camera_snapshot(inherited)
        child.set_render_model(_flipped_snapshot(base, True))

        self.assertTrue(child._e_flip_applied)
        self.assertEqual(child_plotter.camera.elevations, [])
        np.testing.assert_allclose(
            child_plotter.camera.position, inherited["position"], atol=1e-6
        )
        np.testing.assert_allclose(
            child_plotter.camera.focal_point, inherited["focal_point"], atol=1e-6
        )
        np.testing.assert_allclose(
            child_plotter.camera.up, inherited["view_up"], atol=1e-6
        )
        # 后续同状态刷新同样不重复翻转。
        child.set_render_model(_flipped_snapshot(base, True))
        self.assertEqual(child_plotter.camera.elevations, [])


# --------------------------------------------------------------------------- CanvasService 接线


class _FakeDataService:
    def __init__(self) -> None:
        self.capture_calls = 0
        self.axes = ()

    def capture_view_data(
        self,
        view_id=None,
        page_id=None,
        *,
        scope="displayed_current",
        include_source_transforms=True,
    ):
        self.capture_calls += 1
        snapshot = make_volume_snapshot(shape=(6, 5, 4))
        # 故意不写 e_flipped：页面参数 → 3D 渲染面的接线由 CanvasService 负责。
        return replace(snapshot, page_id=page_id or "p-flip")

    def list_axes(self, source_id=None):
        return tuple(self.axes)


class _FakeWorkspace:
    def __init__(self) -> None:
        self.pages = {}
        self.update_calls = []
        self.view_count = 0
        self.return_3d_page = None

    def update_page_params(self, page_id, params, *, recompute=True):
        self.update_calls.append((str(page_id), dict(params), bool(recompute)))
        page = self.pages.get(str(page_id))
        if page is not None:
            provenance = dict(page.provenance or {})
            existing = dict(provenance.get("params") or {})
            existing.update(dict(params))
            provenance["params"] = existing
            self.pages[str(page_id)] = replace(page, provenance=provenance)
        return object()

    def list_views(self):
        return [object() for _ in range(int(self.view_count))]

    def resolve_return_3d_page(self, page_id):
        return self.return_3d_page

    def get_page(self, page_id):
        return self.pages.get(str(page_id))


class _ProbeVolumeProvider:
    page_kind = "probe:eflip3d"
    display_name = "probe eflip 3d"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats = ()

    def __init__(self) -> None:
        self.compute_calls = 0

    def create_initial_params(self, init_args, ctx):
        return dict(init_args or {})

    def compute_render_model(self, page, data, cancel):
        self.compute_calls += 1
        snapshot = data.capture_view_data(
            page_id=str(getattr(page, "page_id", "") or ""), scope="displayed_current"
        )
        return snapshot

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        return FakeViewController(view_id, page, parent_widget)

    def serialize_page(self, page):
        return {}

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        raise RuntimeError("probe export not implemented")


class CanvasServiceEFlipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.data = _FakeDataService()
        self.workspace = _FakeWorkspace()
        self.provider = _ProbeVolumeProvider()
        self.kernel.activate(
            ContribPlugin(service_id=CORE_DATA, service_impl=self.data),
            plugin_id="probe.eflip.data",
        )
        self.kernel.activate(
            ContribPlugin(service_id=CORE_WORKSPACE, service_impl=self.workspace),
            plugin_id="probe.eflip.workspace",
        )
        self.kernel.activate(
            ContribPlugin(page_types=[self.provider]),
            plugin_id="probe.eflip.pages",
        )
        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)

    def test_page_param_e_flipped_reaches_3d_surface_and_flips_camera_once(self):
        page = make_page("p-flip", "probe:eflip3d", "probe.eflip.pages", source_id="src-1")
        self.workspace.pages["p-flip"] = page
        self.canvas.attach_view("v-flip", page, QWidget())
        attached = self.canvas._views["v-flip"]
        surface = attached.surface
        _session, plotter = _enable_native(surface)
        self.canvas.refresh_view("v-flip")
        original_position = tuple(float(v) for v in plotter.camera.position)
        original_up = tuple(float(v) for v in plotter.camera.up)
        original_array = np.asarray(surface._snapshot.array).copy()
        self.assertEqual(plotter.camera.elevations, [])
        self.assertFalse(surface._e_flip_applied)

        # 模拟图像翻转接线：写页面参数 e_flipped（recompute=False）+ 按 e_flipped 刷新。
        updated_on = replace(page, provenance={"params": {"e_flipped": True}})
        self.workspace.pages["p-flip"] = updated_on
        self.canvas.notify_page_updated(updated_on, recompute=False)
        plotter.render_calls = 0
        plotter.renderer.clipping_calls = 0
        captures_before = self.data.capture_calls
        self.canvas.request_refresh(
            "v-flip", cause="e_flipped", quality="exact", page_id="p-flip"
        )
        self.assertEqual(self.data.capture_calls, captures_before + 1)
        self.assertTrue(surface._e_flip_desired)
        self.assertTrue(surface._e_flip_applied)
        self.assertEqual(plotter.camera.elevations, [180.0])
        self.assertEqual(plotter.render_calls, 1)
        self.assertGreaterEqual(plotter.renderer.clipping_calls, 1)
        self.assertTrue(surface._snapshot.e_flipped)
        np.testing.assert_array_equal(np.asarray(surface._snapshot.array), original_array)

        # 翻转回去：第二次过渡，回到原姿态，体素与轴数组仍不动。
        updated_off = replace(page, provenance={"params": {"e_flipped": False}})
        self.workspace.pages["p-flip"] = updated_off
        self.canvas.notify_page_updated(updated_off, recompute=False)
        plotter.render_calls = 0
        self.canvas.request_refresh(
            "v-flip", cause="e_flipped", quality="exact", page_id="p-flip"
        )
        self.assertFalse(surface._e_flip_applied)
        self.assertEqual(plotter.camera.elevations, [180.0, 180.0])
        self.assertEqual(plotter.render_calls, 1)
        np.testing.assert_allclose(plotter.camera.position, original_position, atol=1e-6)
        np.testing.assert_allclose(plotter.camera.up, original_up, atol=1e-6)
        np.testing.assert_array_equal(np.asarray(surface._snapshot.array), original_array)


if __name__ == "__main__":
    unittest.main()
