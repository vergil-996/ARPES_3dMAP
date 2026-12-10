# -*- coding: utf-8 -*-
"""多视图蜂群底座：切焦不误触发、批量刷新不装弹、满视图清载荷、放大模式预捕获与相机继承。

不建真实窗口：主窗口用 ``My3DAnalyzer.__new__`` 的桩实例，体渲染会话用只提供
快照接口的替身；所有断言都落在宿主自己的状态上，不依赖 OpenGL 或实验数据。
"""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtCore import QRect

from bandscope.app.refactored_app import My3DAnalyzer
from bandscope.app.view_integration import ViewWorkspaceController
from tests.support.volume_intro import LEVEL_INFO


class _RecordingPluginSession:
    """只记录取消调用的插件会话替身。"""

    def __init__(self):
        self.cancelled = []

    def cancel_for_surfaces(self, surfaces):
        self.cancelled.append(surfaces)

    def can_play_volume_transition(self, kind=""):
        return True


class _SnapshotSession:
    """体渲染会话替身：提供显示数组快照所需的接口。"""

    def __init__(self, page_shape=(4, 4, 5), bounds=None, full_shape=(4, 4, 5)):
        self.active = True
        self.shape = tuple(page_shape)
        self._bounds = tuple(bounds) if bounds is not None else None
        self._full_shape = tuple(full_shape)
        self.level_info = {"black_value": 0.0, "white_value": 1.0, "data_min": 0.0, "data_max": 1.0}

    def export_display_arrays(self):
        count = int(np.prod(self.shape))
        return np.zeros((count, 2), dtype=np.float32)

    def clear(self, *, render=False):
        pass

    def domain(self):
        bounds = self._bounds if self._bounds is not None else (0, 0, 0, 0, 0, 0)
        return self._full_shape, bounds


class _RecordingOverlay:
    def __init__(self):
        self.active = True
        self.cleared = 0

    def clear(self, *, render=False):
        self.cleared += 1
        self.active = False


class _FakeStack:
    def hide(self):
        pass


def _surfaces(view_id, *, volume_session=None, last_3d_spec=None, overlay=None):
    return SimpleNamespace(
        view_id=view_id,
        plotter=SimpleNamespace(iren=None, render=lambda: None),
        volume_session=volume_session,
        intro_overlay=overlay,
        last_3d_spec=last_3d_spec,
        canvas_tool_overlay=None,
        interaction=None,
        stack=_FakeStack(),
        set_interactive=lambda enabled: None,
        set_focused=lambda focused: None,
    )


def _spec(page_id, *, source_page_id=None, params=None):
    return SimpleNamespace(
        page_id=page_id,
        title=page_id,
        page_kind="home",
        source_page_id=source_page_id,
        params=dict(params or {}),
    )


def _crop_params():
    return {"crop_regions": [{"operation": "crop"}]}


def _host(*surfaces, zoomed=False, bulk=False, pages=None):
    host = My3DAnalyzer.__new__(My3DAnalyzer)
    host.__dict__["_view_surfaces"] = {item.view_id: item for item in surfaces}
    host.__dict__["_active_surfaces"] = surfaces[0] if surfaces else None
    host.__dict__["_pending_volume_transition"] = None
    host.__dict__["_last_3d_spec"] = None
    host.__dict__["_view_bulk_refresh"] = bool(bulk)
    host.plugin_session = _RecordingPluginSession()
    workspace = SimpleNamespace(
        current_spec=lambda: None,
        view_grid=SimpleNamespace(
            is_zoomed=lambda: bool(zoomed),
            park_surface=lambda view_id: None,
        ),
    )
    if pages is not None:
        table = {str(page.page_id): page for page in pages}
        workspace.page_by_id = lambda page_id: table.get(str(page_id))
    host.left_workspace = workspace
    return host


class _Camera:
    def __init__(self, position, focal_point, view_up, *, parallel=False, scale=1.0):
        self.position = tuple(float(value) for value in position)
        self.focal_point = tuple(float(value) for value in focal_point)
        self.up = tuple(float(value) for value in view_up)
        self.distance = float(np.linalg.norm(np.asarray(self.position) - np.asarray(self.focal_point)))
        self._parallel = bool(parallel)
        self._scale = float(scale)
        self.orthogonalized = 0

    def GetParallelProjection(self):
        return self._parallel

    def SetParallelProjection(self, value):
        self._parallel = bool(value)

    def GetParallelScale(self):
        return self._scale

    def SetParallelScale(self, value):
        self._scale = float(value)

    def OrthogonalizeViewUp(self):
        self.orthogonalized += 1


class _Plotter:
    def __init__(self, camera, *, reset_to=None):
        self.camera = camera
        self._reset_to = reset_to
        self.reset_calls = 0
        self.clipping = 0
        self.renderer = SimpleNamespace(ResetCameraClippingRange=self._reset_clipping)

    def _reset_clipping(self):
        self.clipping += 1

    def reset_camera(self):
        self.reset_calls += 1
        if self._reset_to is not None:
            self.camera.focal_point = tuple(self._reset_to[0])
            self.camera.distance = float(self._reset_to[1])


class FlatTransitionTests(unittest.TestCase):
    def test_clicking_between_flat_views_does_not_arm_a_transition(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        first = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        second = _surfaces("v2", volume_session=_SnapshotSession(), last_3d_spec=child)
        host = _host(first, second)
        host.__dict__["_active_surfaces"] = second  # activate_view 先切渲染面

        host._arm_page_transition(child)

        self.assertIsNone(host.__dict__["_pending_volume_transition"])

    def test_a_new_view_does_not_fall_back_to_the_window_level_page(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        first = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        fresh = _surfaces("v2", volume_session=_SnapshotSession(), last_3d_spec=None)
        host = _host(first, fresh)
        host.__dict__["_last_3d_spec"] = parent
        host.__dict__["_active_surfaces"] = fresh

        host._arm_page_transition(child)

        # 拖入新视图：新视图没有上一 3D 页，不能拿窗口级记录补一个退场。
        self.assertIsNone(host.__dict__["_pending_volume_transition"])

    def test_bulk_refresh_clears_pending_payloads_and_skips_arming(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        surfaces = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        host = _host(surfaces, bulk=True)
        host.__dict__["_pending_volume_transition"] = {"page_id": "cut", "kind": "exit"}
        host.__dict__["_blurred_zoom_source"] = {"spec": parent, "context": {}, "outgoing": None}

        host._arm_page_transition(child)

        self.assertIsNone(host.__dict__["_pending_volume_transition"])
        self.assertIsNone(host.__dict__.get("_blurred_zoom_source"))

    def test_blur_cancels_the_old_view_animations_even_outside_zoom(self):
        surfaces = _surfaces(
            "v1", volume_session=_SnapshotSession(), last_3d_spec=_spec("home")
        )
        host = _host(surfaces, zoomed=False)

        host._on_view_about_to_blur("v1")

        self.assertEqual(host.plugin_session.cancelled, [surfaces])
        self.assertNotIn("_blurred_zoom_source", host.__dict__)


class ZoomedTransitionTests(unittest.TestCase):
    def _zoom_host(self, first, second):
        host = _host(first, second, zoomed=True)
        host.__dict__["_active_surfaces"] = first
        host.__dict__["active_page_spec"] = first.last_3d_spec
        host.__dict__["current_render_context"] = {"view": "3d", "data": np.zeros((4, 4, 5))}
        return host

    def test_blur_captures_the_outgoing_display_before_the_surface_switch(self):
        parent = _spec("home")
        first = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        second = _surfaces("v2", volume_session=_SnapshotSession(), last_3d_spec=None)
        host = self._zoom_host(first, second)

        host._on_view_about_to_blur("v1")

        blurred = host.__dict__["_blurred_zoom_source"]
        self.assertIs(blurred["spec"], parent)
        self.assertEqual(blurred["view_id"], "v1")
        self.assertEqual(blurred["outgoing"]["page_id"], "home")
        self.assertIs(blurred["context"], host.__dict__["current_render_context"])
        self.assertEqual(host.plugin_session.cancelled, [first])

    def test_parent_to_child_uses_the_pre_captured_outgoing(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        first = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        second = _surfaces("v2", volume_session=_SnapshotSession(), last_3d_spec=None)
        host = self._zoom_host(first, second)
        host._on_view_about_to_blur("v1")
        outgoing = host.__dict__["_blurred_zoom_source"]["outgoing"]
        host._compute_render_context = lambda spec: {"view": "3d"}
        host.__dict__["_active_surfaces"] = second

        host._arm_page_transition(child)

        payload = host.__dict__["_pending_volume_transition"]
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "auto")
        self.assertEqual(payload["page_id"], "cut")
        self.assertIs(payload["outgoing"], outgoing)
        self.assertIsNone(host.__dict__.get("_blurred_zoom_source"))

    def test_child_to_parent_uses_the_pre_captured_outgoing(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        first = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=child)
        second = _surfaces("v2", volume_session=_SnapshotSession(), last_3d_spec=None)
        host = self._zoom_host(first, second)
        host._on_view_about_to_blur("v1")
        outgoing = host.__dict__["_blurred_zoom_source"]["outgoing"]
        host._compute_render_context = lambda spec: {"view": "3d"}
        host.__dict__["_active_surfaces"] = second

        host._arm_page_transition(parent)

        payload = host.__dict__["_pending_volume_transition"]
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "auto")
        self.assertEqual(payload["page_id"], "home")
        self.assertIs(payload["outgoing"], outgoing)


class SiblingAndAncestorTransitionTests(unittest.TestCase):
    """放大模式下同源任意两页：方向留到 auto 判定，装弹只捕获上一页。"""

    def _zoomed_host(self, first, second, pages):
        host = _host(first, second, zoomed=True, pages=pages)
        host.__dict__["_active_surfaces"] = first
        host.__dict__["active_page_spec"] = first.last_3d_spec
        host.__dict__["current_render_context"] = {
            "view": "3d", "data": np.zeros((4, 4, 5))
        }
        return host

    def test_sibling_crops_arm_an_auto_payload_from_the_pre_captured_outgoing(self):
        parent = _spec("home")
        first_crop = _spec("cut-a", source_page_id="home", params=_crop_params())
        second_crop = _spec("cut-b", source_page_id="home", params=_crop_params())
        first = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=first_crop)
        second = _surfaces("v2", volume_session=_SnapshotSession(), last_3d_spec=None)
        host = self._zoomed_host(first, second, [parent, first_crop, second_crop])

        host._on_view_about_to_blur("v1")
        blurred = host.__dict__["_blurred_zoom_source"]
        host._compute_render_context = lambda spec: {"view": "3d"}
        host.__dict__["_active_surfaces"] = second
        host._arm_page_transition(second_crop)

        payload = host.__dict__["_pending_volume_transition"]
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "auto")
        self.assertEqual(payload["page_id"], "cut-b")
        self.assertEqual(payload["other"]["page_id"], "cut-a")
        self.assertIs(payload["outgoing"], blurred["outgoing"])

    def test_ancestor_and_grandchild_arm_an_auto_payload(self):
        root = _spec("home")
        middle = _spec("cut-a", source_page_id="home", params=_crop_params())
        leaf = _spec("cut-a1", source_page_id="cut-a", params=_crop_params())
        first = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=leaf)
        second = _surfaces("v2", volume_session=_SnapshotSession(), last_3d_spec=None)
        host = self._zoomed_host(first, second, [root, middle, leaf])

        host._on_view_about_to_blur("v1")
        host._compute_render_context = lambda spec: {"view": "3d"}
        host.__dict__["_active_surfaces"] = second
        host._arm_page_transition(root)

        payload = host.__dict__["_pending_volume_transition"]
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "auto")
        self.assertEqual(payload["other"]["page_id"], "cut-a1")

    def test_a_page_outside_the_workspace_is_not_armed(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        surfaces = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=child)
        host = _host(surfaces, pages=[parent, child])
        host.__dict__["_active_surfaces"] = surfaces
        host._compute_render_context = lambda spec: {"view": "3d"}
        foreign = _spec("foreign", source_page_id="cut", params=_crop_params())

        host._arm_page_transition(foreign)

        self.assertIsNone(host.__dict__["_pending_volume_transition"])


class SingleViewTransitionTests(unittest.TestCase):
    """单视图换页：同一套渲染面重绑到另一张同源 3D 页也播过渡。"""

    def test_single_view_switch_between_sibling_crops_arms_auto(self):
        parent = _spec("home")
        first_crop = _spec("cut-a", source_page_id="home", params=_crop_params())
        second_crop = _spec("cut-b", source_page_id="home", params=_crop_params())
        surfaces = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=first_crop)
        host = _host(surfaces, pages=[parent, first_crop, second_crop])
        host.__dict__["_active_surfaces"] = surfaces
        host._compute_render_context = lambda spec: {
            "view": "3d", "data": np.zeros((4, 4, 5))
        }

        host._arm_page_transition(second_crop)

        payload = host.__dict__["_pending_volume_transition"]
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "auto")
        self.assertEqual(payload["page_id"], "cut-b")
        self.assertEqual(payload["other"]["page_id"], "cut-a")

    def test_a_2d_page_is_dropped_before_the_transition_starts(self):
        from bandscope.app.refactored_app import My3DAnalyzer as Analyzer

        host = Analyzer.__new__(Analyzer)
        host.__dict__["_pending_volume_transition"] = {
            "kind": "auto", "page_id": "cut", "other": {}
        }
        host.__dict__["_last_3d_spec"] = None
        host.plugin_session = _RecordingPluginSession()

        host._maybe_start_volume_transition({"view": "2d"}, SimpleNamespace(page_id="cut"))

        self.assertIsNone(host.__dict__.get("_pending_volume_transition"))


class AutoDispatchTests(unittest.TestCase):
    """主窗口把 auto 载荷原样交给宿主：方向由 PluginSession 按真实上下文判定。"""

    def test_auto_payload_is_forwarded_with_the_previous_page(self):
        class _Session:
            def __init__(self):
                self.calls = []

            def begin_volume_transition(self, kind, other, **kwargs):
                self.calls.append((kind, other, kwargs))
                return True

        host = My3DAnalyzer.__new__(My3DAnalyzer)
        host.plugin_session = _Session()
        other = {"page_id": "home", "data": np.zeros((2, 2, 2)), "full_shape": (2, 2, 2)}
        host.__dict__["_pending_volume_transition"] = {
            "kind": "auto", "page_id": "cut", "other": other
        }

        host._maybe_start_volume_transition(
            {"view": "3d"}, SimpleNamespace(page_id="cut")
        )

        self.assertEqual(host.plugin_session.calls, [("auto", other, {})])
        self.assertIsNone(host.__dict__.get("_pending_volume_transition"))


class ViewRejectionTests(unittest.TestCase):
    def test_max_views_drops_the_pending_payload_for_the_rejected_page(self):
        host = SimpleNamespace()
        pending = {"kind": "exit", "page_id": "cut", "other": {}}
        host.__dict__["_pending_volume_transition"] = pending
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        controller.workspace = None

        ViewWorkspaceController.on_view_open_rejected(controller, "cut", "max_views")

        self.assertIsNone(host.__dict__["_pending_volume_transition"])

    def test_other_reasons_keep_the_payload(self):
        host = SimpleNamespace()
        host.__dict__["_pending_volume_transition"] = {"kind": "exit", "page_id": "cut"}
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        controller.workspace = None

        ViewWorkspaceController.on_view_open_rejected(controller, "cut", "other")

        self.assertIsNotNone(host.__dict__["_pending_volume_transition"])


class ViewSurfaceCleanupTests(unittest.TestCase):
    def test_resetting_a_surface_cancels_its_animation_and_releases_the_overlay(self):
        overlay = _RecordingOverlay()
        surfaces = _surfaces(
            "v1", volume_session=_SnapshotSession(), overlay=overlay,
            last_3d_spec=_spec("home"),
        )
        host = _host(surfaces)

        My3DAnalyzer._reset_view_interaction(surfaces, host)

        self.assertEqual(host.plugin_session.cancelled, [surfaces])
        self.assertEqual(overlay.cleared, 1)
        self.assertFalse(overlay.active)
        self.assertIsNone(surfaces.intro_overlay)
        self.assertIsNone(surfaces.last_3d_spec)

    def test_closing_and_reusing_a_surface_leaves_no_animation_binding(self):
        overlay = _RecordingOverlay()
        first = _surfaces("v1", volume_session=_SnapshotSession(), overlay=overlay)
        spare = _surfaces("v2", volume_session=_SnapshotSession())
        host = _host(first, spare)
        registry = host.__dict__["_view_surfaces"]
        host.__dict__["_active_surfaces"] = first

        host._destroy_view_surfaces("v1")

        self.assertEqual(host.plugin_session.cancelled, [first])
        self.assertIsNone(first.intro_overlay)
        self.assertIsNone(first.last_3d_spec)
        self.assertFalse(overlay.active)
        self.assertIsNone(first.view_id)
        self.assertIn(first, host.__dict__["_surface_pool"])
        self.assertNotIn("v1", registry)

        reused = host._surfaces_for_view("v3")

        self.assertIs(reused, first)
        self.assertEqual(reused.view_id, "v3")
        # 复用池接手前又清了一次，没有悬空的旧叠加层。
        self.assertIsNone(reused.intro_overlay)
        self.assertGreaterEqual(overlay.cleared, 1)


class InheritedCameraTests(unittest.TestCase):
    def test_same_bounds_reuse_the_parent_camera_exactly(self):
        camera = _Camera((0.0, 0.0, 10.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0), parallel=True, scale=7.5)
        plotter = _Plotter(camera)
        host = My3DAnalyzer.__new__(My3DAnalyzer)
        host.plotter = plotter
        host.__dict__["_camera_e_flip_applied"] = False
        inherited = {
            "position": (0.0, 0.0, 10.0),
            "focal_point": (0.0, 0.0, 0.0),
            "view_up": (0.0, 1.0, 0.0),
            "parallel_projection": True,
            "parallel_scale": 7.5,
            "e_flip_applied": True,
            "bounds": {"shape": (4, 4, 5), "data_bounds": (), "full_shape": (4, 4, 5)},
        }

        self.assertTrue(host._apply_inherited_3d_camera(inherited, same_bounds=True))

        self.assertEqual(plotter.reset_calls, 0)
        self.assertEqual(camera.position, (0.0, 0.0, 10.0))
        self.assertEqual(camera.focal_point, (0.0, 0.0, 0.0))
        self.assertEqual(camera.up, (0.0, 1.0, 0.0))
        self.assertTrue(camera.GetParallelProjection())
        self.assertEqual(camera.GetParallelScale(), 7.5)
        self.assertTrue(host.__dict__["_camera_e_flip_applied"])
        self.assertEqual(plotter.clipping, 1)

    def test_changed_bounds_keep_the_direction_but_recenter_and_fit(self):
        camera = _Camera((0.0, 0.0, 10.0), (0.0, 0.0, 0.0), (0.0, 1.0, 0.0), parallel=False, scale=1.0)
        plotter = _Plotter(camera, reset_to=((1.0, 2.0, 3.0), 40.0))
        host = My3DAnalyzer.__new__(My3DAnalyzer)
        host.plotter = plotter
        host.__dict__["_camera_e_flip_applied"] = False
        inherited = {
            "position": (0.0, 0.0, 10.0),
            "focal_point": (0.0, 0.0, 0.0),
            "view_up": (0.0, 1.0, 0.0),
            "parallel_projection": False,
            "parallel_scale": 7.5,
            "e_flip_applied": True,
            "bounds": {"shape": (4, 4, 5), "data_bounds": (), "full_shape": (4, 4, 5)},
        }

        self.assertTrue(host._apply_inherited_3d_camera(inherited, same_bounds=False))

        self.assertEqual(plotter.reset_calls, 1)
        # 焦点换成新数据体的中心，距离用 reset_camera 的适配值，方向保持父视图的 +Z。
        self.assertEqual(camera.focal_point, (1.0, 2.0, 3.0))
        np.testing.assert_allclose(camera.position, (1.0, 2.0, 43.0))
        self.assertEqual(camera.up, (0.0, 1.0, 0.0))
        self.assertFalse(camera.GetParallelProjection())
        # 包围盒变了就不沿用父视图的平行缩放（那是旧包围盒的适配值）。
        self.assertEqual(camera.GetParallelScale(), 1.0)
        self.assertTrue(host.__dict__["_camera_e_flip_applied"])

    def test_inherited_camera_is_consumed_only_once(self):
        host = My3DAnalyzer.__new__(My3DAnalyzer)
        spec = _spec("cut")
        spec.params["inherit_camera_from"] = {"position": (0.0, 0.0, 1.0)}

        first = host._take_inherited_3d_camera(spec)
        second = host._take_inherited_3d_camera(spec)

        self.assertEqual(first["position"], (0.0, 0.0, 1.0))
        self.assertIsNone(second)
        self.assertNotIn("inherit_camera_from", spec.params)


class _MigrationCamera:
    position = (0.0, 0.0, 10.0)
    focal_point = (0.0, 0.0, 0.0)
    up = (0.0, 1.0, 0.0)

    def GetViewAngle(self):
        return 30.0

    def GetParallelProjection(self):
        return False

    def GetParallelScale(self):
        return 1.0


class _MigrationPlotter:
    """只提供相机 / 视口尺寸与渲染计数的画布替身。"""

    def __init__(self):
        self.camera = _MigrationCamera()
        self.renderer = SimpleNamespace(GetSize=lambda: (200, 100))
        self.rendered = 0

    def render(self):
        self.rendered += 1


class _MigrationVolume:
    """体渲染会话替身：迁移只读 active / level_data / level_info / world_frame。"""

    def __init__(self, data, *, origin=(0.0, 0.0, 0.0), spacing=(1.0, 1.0, 1.0)):
        self.active = True
        self.level_data = np.asarray(data, dtype=np.float32)
        self.shape = self.level_data.shape
        self.level_info = dict(LEVEL_INFO)
        self._origin = tuple(float(value) for value in origin)
        self._spacing = tuple(float(value) for value in spacing)
        self.rebuild_count = 0
        self.data_update_count = 0

    def world_frame(self):
        return self._origin, self._spacing


class _MigrationGrid:
    """视图网格替身：只回答可见视图与画面区矩形。"""

    def __init__(self, rects, *, order=None):
        self._rects = dict(rects)
        self._order = list(order) if order is not None else list(self._rects)
        self._zoomed = False

    def is_zoomed(self):
        return self._zoomed

    def visible_view_ids(self):
        return list(self._order)

    def view_body_rect(self, view_id):
        return self._rects.get(str(view_id))

    def park_surface(self, view_id):
        return None


class _MigrationPluginSession:
    """记录迁移几何的插件会话替身；可声明不支持迁移或拒绝启动。"""

    def __init__(self, *, parameters=(12, 1.0), started=True):
        self.parameters = parameters
        self.started = bool(started)
        self.geometry = None
        self.migration_calls = 0
        self.transition_calls = []
        self.cancelled = 0

    def migration_parameters(self):
        return self.parameters

    def begin_volume_migration(self, geometry):
        self.migration_calls += 1
        self.geometry = geometry
        return self.started

    def begin_volume_transition(self, kind, other, **kwargs):
        self.transition_calls.append((str(kind), other, dict(kwargs)))
        return True

    def cancel_volume_migration(self):
        self.cancelled += 1

    def cancel_for_surfaces(self, surfaces):
        self.cancelled += 1

    def can_play_volume_transition(self, kind=""):
        return True


def _migration_surfaces(view_id, volume, spec):
    surfaces = _surfaces(view_id, volume_session=volume, last_3d_spec=spec)
    surfaces.plotter = _MigrationPlotter()
    return surfaces


def _migration_host(out_surfaces, in_surfaces, *, grid, session):
    host = My3DAnalyzer.__new__(My3DAnalyzer)
    host.__dict__["_view_surfaces"] = {
        out_surfaces.view_id: out_surfaces,
        in_surfaces.view_id: in_surfaces,
    }
    host.__dict__["_active_surfaces"] = in_surfaces
    host.__dict__["_pending_volume_transition"] = None
    host.__dict__["_pending_volume_migration"] = None
    host.__dict__["_last_3d_spec"] = None
    host.plugin_session = session
    host.left_workspace = SimpleNamespace(current_spec=lambda: None, view_grid=grid)
    host.page_render = SimpleNamespace(get_selected_cmap=lambda: "magma")
    return host


class _MigrationCase(unittest.TestCase):
    """迁移判定用例的公共夹具（不含测试，避免子类重复继承）。"""

    def setUp(self):
        self.full_shape = (6, 5, 4)
        rng = np.random.default_rng(11)
        self.full = np.asarray(rng.random(self.full_shape), dtype=np.float32)
        bounds = (0, self.full_shape[0] - 1, 0, self.full_shape[1] - 1, 1, 2)
        self.cropped = np.ascontiguousarray(self.full[:, :, 1:3])
        self.full_context = {
            "view": "3d",
            "data": self.full,
            "full_shape": self.full_shape,
            "data_bounds": None,
        }
        self.cropped_context = {
            "view": "3d",
            "data": self.cropped,
            "full_shape": self.full_shape,
            "data_bounds": bounds,
        }
        self.parent = _spec("home")
        self.child = _spec("cut", source_page_id="home", params=_crop_params())
        volume_out = _MigrationVolume(self.full)
        volume_in = _MigrationVolume(self.cropped, origin=(0.0, 0.0, 1.0))
        self.surfaces_out = _migration_surfaces("v1", volume_out, self.parent)
        self.surfaces_in = _migration_surfaces("v2", volume_in, self.child)
        self.grid = _MigrationGrid(
            {"v1": QRect(0, 0, 300, 240), "v2": QRect(300, 0, 300, 240)}
        )
        self.session = _MigrationPluginSession()
        self.host = _migration_host(
            self.surfaces_out, self.surfaces_in, grid=self.grid, session=self.session
        )
        self.host.__dict__["_pending_volume_migration"] = {
            "page_id": "cut",
            "source_view_id": "v1",
            "other": {
                "data": self.full,
                "full_shape": self.full_shape,
                "data_bounds": None,
                "page_id": "home",
            },
            "context": self.full_context,
            "cmap": "viridis",
        }
        self.host.__dict__["_pending_volume_transition"] = {
            "kind": "exit",
            "page_id": "cut",
            "other": {"data": self.full, "full_shape": self.full_shape, "page_id": "home"},
            "outgoing": {"display": np.zeros((120, 2), dtype=np.float32)},
        }

    def _start(self):
        return self.host._maybe_start_volume_migration(self.cropped_context, self.child)


class MigrationGeometryTests(_MigrationCase):
    """平铺多视图裁剪：只抽样一次，两套坐标 / 权重一一对应。"""

    def test_migration_samples_once_and_maps_the_same_voxels_into_both_grids(self):
        self.assertTrue(self._start())
        geometry = self.session.geometry
        self.assertEqual(self.session.migration_calls, 1)
        self.assertIsNotNone(geometry)
        count = geometry["flat_out"].size
        self.assertGreater(count, 0)
        self.assertEqual(geometry["flat_in"].size, count)
        self.assertEqual(geometry["targets_out"].shape, (count, 3))
        self.assertEqual(geometry["targets_in"].shape, (count, 3))
        self.assertEqual(geometry["weights_out"].size, count)
        self.assertEqual(geometry["weights_in"].size, count)
        # 同一个物理体素：V1 的 C 序下标映射回完整网格后等于 V2 的下标。
        ny, nz = self.full_shape[1], self.full_shape[2]
        ix = geometry["flat_out"] // (ny * nz)
        iy = (geometry["flat_out"] // nz) % ny
        iz = geometry["flat_out"] % nz
        v2_ny, v2_nz = self.cropped.shape[1], self.cropped.shape[2]
        vx = geometry["flat_in"] // (v2_ny * v2_nz)
        vy = (geometry["flat_in"] // v2_nz) % v2_ny
        vz = geometry["flat_in"] % v2_nz
        np.testing.assert_array_equal(vx, ix)
        np.testing.assert_array_equal(vy, iy)
        np.testing.assert_array_equal(vz, iz - 1)
        # 迁移接管本次变化：同页的单视图退场载荷被丢掉。
        self.assertIsNone(self.host.__dict__["_pending_volume_transition"])
        self.assertIsNone(self.host.__dict__.get("_pending_volume_migration"))

    def test_direction_is_a_unit_vector_and_the_escape_distance_is_positive(self):
        self.assertTrue(self._start())
        geometry = self.session.geometry
        for key in ("direction_out", "direction_in"):
            vector = np.asarray(geometry[key], dtype=np.float64)
            self.assertEqual(vector.shape, (3,))
            self.assertAlmostEqual(float(np.linalg.norm(vector)), 1.0, places=6)
        self.assertGreater(geometry["distance_out"], 0.0)
        self.assertGreater(geometry["distance_in"], 0.0)
        # 两视图左右排列：屏幕方向投影到默认相机基底后仍在 +X 上。
        np.testing.assert_allclose(geometry["direction_out"], (1.0, 0.0, 0.0), atol=1e-6)

    def test_a_cancelled_migration_keeps_the_single_view_payload_for_fallback(self):
        self.session.started = False
        self.assertFalse(self._start())
        payload = self.host.__dict__["_pending_volume_transition"]
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "exit")
        # 回退链路照旧：主窗口随后把单视图退场交给宿主。
        self.host._maybe_start_volume_transition(self.cropped_context, self.child)
        self.assertEqual(len(self.session.transition_calls), 1)
        self.assertEqual(self.session.transition_calls[0][0], "exit")


class MigrationFallbackTests(_MigrationCase):
    """任一前置条件不满足都回退单视图路径，且不消费单视图载荷。"""

    def test_zoomed_mode_falls_back(self):
        self.grid._zoomed = True
        self.assertFalse(self._start())
        self.assertEqual(self.session.migration_calls, 0)
        self.assertIsNotNone(self.host.__dict__["_pending_volume_transition"])

    def test_a_plugin_without_migration_support_falls_back(self):
        self.session.parameters = None
        self.assertFalse(self._start())
        self.assertEqual(self.session.migration_calls, 0)
        self.assertIsNotNone(self.host.__dict__["_pending_volume_transition"])

    def test_a_source_view_outside_the_grid_falls_back(self):
        self.grid._order = ["v2"]
        self.assertFalse(self._start())
        self.assertEqual(self.session.migration_calls, 0)
        self.assertIsNotNone(self.host.__dict__["_pending_volume_transition"])

    def test_a_volume_over_the_reveal_limit_falls_back(self):
        from bandscope.extensions import plugin_host

        with mock.patch.object(plugin_host, "INTRO_REVEAL_MAX_VOXELS", 5):
            self.assertFalse(self._start())
        self.assertEqual(self.session.migration_calls, 0)
        self.assertIsNotNone(self.host.__dict__["_pending_volume_transition"])

    def test_a_missing_source_session_falls_back(self):
        self.surfaces_out.volume_session.active = False
        self.assertFalse(self._start())
        self.assertEqual(self.session.migration_calls, 0)

    def test_a_two_dimensional_page_drops_both_payloads(self):
        self.assertFalse(
            self.host._maybe_start_volume_migration({"view": "2d"}, self.child)
        )
        self.assertIsNone(self.host.__dict__["_pending_volume_transition"])
        self.assertIsNone(self.host.__dict__.get("_pending_volume_migration"))

    def test_an_empty_retained_mask_drops_both_payloads(self):
        empty = np.full_like(self.cropped, np.nan)
        empty_context = dict(self.cropped_context, data=empty)
        self.assertFalse(self.host._maybe_start_volume_migration(empty_context, self.child))
        self.assertIsNone(self.host.__dict__["_pending_volume_transition"])
        self.assertIsNone(self.host.__dict__.get("_pending_volume_migration"))
        self.assertEqual(self.session.migration_calls, 0)


class MigrationPayloadLifecycleTests(unittest.TestCase):
    def test_stale_migration_payload_is_dropped_on_another_page_activation(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        surfaces = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        host = _host(surfaces)
        host.__dict__["_pending_volume_migration"] = {"page_id": "stale"}
        host._compute_render_context = lambda spec: {
            "view": "3d", "data": np.zeros((2, 2, 2))
        }
        host._arm_page_transition(child)
        self.assertIsNone(host.__dict__["_pending_volume_migration"])

    def test_same_page_keeps_the_migration_payload(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        surfaces = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        host = _host(surfaces)
        payload = {"page_id": "cut", "source_view_id": "v1"}
        host.__dict__["_pending_volume_migration"] = payload
        host.__dict__["_pending_volume_transition"] = {"kind": "exit", "page_id": "cut"}
        host._arm_page_transition(child)
        self.assertIs(host.__dict__["_pending_volume_migration"], payload)

    def test_bulk_refresh_clears_the_migration_payload(self):
        parent = _spec("home")
        child = _spec("cut", source_page_id="home", params=_crop_params())
        surfaces = _surfaces("v1", volume_session=_SnapshotSession(), last_3d_spec=parent)
        host = _host(surfaces, bulk=True)
        host.__dict__["_pending_volume_migration"] = {"page_id": "cut"}
        host._arm_page_transition(child)
        self.assertIsNone(host.__dict__["_pending_volume_migration"])

    def test_view_rejection_clears_the_migration_payload(self):
        host = SimpleNamespace()
        host.__dict__["_pending_volume_migration"] = {"kind": "migration", "page_id": "cut"}
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        controller.workspace = None
        ViewWorkspaceController.on_view_open_rejected(controller, "cut", "max_views")
        self.assertIsNone(host.__dict__["_pending_volume_migration"])

    def test_max_views_rejection_keeps_other_pages(self):
        host = SimpleNamespace()
        host.__dict__["_pending_volume_migration"] = {"page_id": "other"}
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        controller.workspace = None
        ViewWorkspaceController.on_view_open_rejected(controller, "cut", "max_views")
        self.assertIsNotNone(host.__dict__["_pending_volume_migration"])


class MigrationInterruptWiringTests(unittest.TestCase):
    """换序 / 尺寸变化都路由到同一个成对收尾入口。"""

    def test_view_inventory_change_cancels_the_migration(self):
        host = SimpleNamespace()
        host.__dict__["cancelled"] = 0
        host._cancel_volume_migration = lambda: host.__dict__.__setitem__(
            "cancelled", host.__dict__["cancelled"] + 1
        )
        host._sync_view_zoom_tools = lambda: None
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        controller.workspace = None
        ViewWorkspaceController._on_view_inventory_changed(controller)
        self.assertEqual(host.__dict__["cancelled"], 1)

    def test_grid_geometry_change_cancels_the_migration(self):
        host = SimpleNamespace()
        host.__dict__["cancelled"] = 0

        def cancel():
            host.__dict__["cancelled"] += 1

        host._cancel_volume_migration = cancel
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        controller.workspace = None
        ViewWorkspaceController._on_view_geometry_changed(controller)
        self.assertEqual(host.__dict__["cancelled"], 1)
        # 宿主侧的取消入口只转给插件会话。
        session = _MigrationPluginSession()
        bare = My3DAnalyzer.__new__(My3DAnalyzer)
        bare.plugin_session = session
        My3DAnalyzer._cancel_volume_migration(bare)
        self.assertEqual(session.cancelled, 1)


    def test_clicking_another_view_cancels_the_migration_before_the_snapshot(self):
        events = []
        host = SimpleNamespace()
        host.__dict__["_cancel_volume_migration"] = lambda: events.append("cancel")
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        workspace = SimpleNamespace(active_view_id="v1", activation_counter=0)
        workspace.activate_view = lambda view_id: (events.append("activate"), True)[1]
        controller.workspace = workspace
        controller.capture_snapshot = lambda view_id: events.append("snapshot:" + str(view_id))
        controller._request_host_render = lambda: events.append("render")
        controller._notify_canvas_layout = lambda: events.append("layout")

        ViewWorkspaceController.on_view_clicked(controller, "v2")

        # 迁移收尾必须发生在快照之前：快照拍到的应是稳定画面。
        self.assertEqual(events[:2], ["cancel", "snapshot:v1"])

    def test_clicking_the_same_view_does_not_cancel_or_snapshot(self):
        events = []
        host = SimpleNamespace()
        host.__dict__["_cancel_volume_migration"] = lambda: events.append("cancel")
        controller = ViewWorkspaceController.__new__(ViewWorkspaceController)
        controller.host = host
        workspace = SimpleNamespace(active_view_id="v1", activation_counter=0)
        workspace.activate_view = lambda view_id: (events.append("activate"), True)[1]
        controller.workspace = workspace
        controller.capture_snapshot = lambda view_id: events.append("snapshot")
        controller._request_host_render = lambda: events.append("render")
        controller._notify_canvas_layout = lambda: events.append("layout")

        ViewWorkspaceController.on_view_clicked(controller, "v1")

        self.assertEqual(events, ["activate", "layout"])


class ViewGridBodyRectTests(unittest.TestCase):
    """迁移方向查询：只读几何，缺失 / 空矩形返回 None。"""

    def test_returns_a_copy_of_the_body_geometry(self):
        from bandscope.ui.view_grid import ViewGrid

        grid = ViewGrid.__new__(ViewGrid)
        grid.__dict__["_body_rects"] = {
            "v1": QRect(10, 12, 100, 80),
            "v2": QRect(),
        }
        rect = grid.view_body_rect("v1")
        self.assertIsNotNone(rect)
        self.assertEqual(rect.getRect(), (10, 12, 100, 80))
        rect.setLeft(0)
        self.assertEqual(grid.view_body_rect("v1").left(), 10)
        self.assertIsNone(grid.view_body_rect("v2"))
        self.assertIsNone(grid.view_body_rect("missing"))


if __name__ == "__main__":
    unittest.main()