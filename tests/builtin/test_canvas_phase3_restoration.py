# -*- coding: utf-8 -*-
"""第 3 阶段画布侧恢复回归：
- 「处理分析」右键子菜单（G5-001 / G6-074）
- 工具切换事件与 Esc 两级退出（G4-004）
- 轻量相机位姿路径（G3-006）、重置视角、相机 sink 门控（G3-004）与持久化（G3-005）
- 显示坐标入口（G3-009）
- 3D 裁剪子页相机继承（G4-008）
"""
from __future__ import annotations

import os
import unittest
from dataclasses import replace
from typing import Any, Mapping

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from PyQt5.QtCore import QEvent, QPoint, Qt
from PyQt5.QtGui import QKeyEvent
from PyQt5.QtWidgets import QAction, QApplication, QLabel, QMenu, QWidget

from bandscope.builtin.canvas.context_menu import (
    CANVAS_SHOW_AXES_CHANGED_TOPIC,
)
from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.service import CANVAS_CAMERA_CHANGED_TOPIC
from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
from bandscope.contracts.canvas import EventAction
from bandscope.contracts.data import AxisSpec
from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_WORKSPACE,
    EVENT_CANVAS_TOOL_CHANGED,
    EXT_UI_SLOTS,
)
from bandscope.contracts.ui import (
    AnchorSpec,
    SlotContribution,
    VisibilityPredicate,
    WorkspaceContext,
)
from bandscope.core.axis_interval import AxisSpace
from bandscope.core.camera_pose import (
    DEFAULT_AZIMUTH,
    DEFAULT_ELEVATION,
    DEFAULT_ROLL,
    pose_from_vectors,
)
from bandscope.core.slice_locator_scene import SliceLocatorScene
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    FakeViewController,
    ToolProvider,
    ensure_app,
    install_harness_extension_owners,
    make_map_snapshot,
    make_page,
    make_volume_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


# --------------------------------------------------------------------------- 记录替身


class _FakeCamera:
    def __init__(self) -> None:
        self.position = (1.0, 1.0, 1.0)
        self.focal_point = (0.0, 0.0, 0.0)
        self.up = (0.0, 1.0, 0.0)
        self.distance = 1.7
        self.orthogonalize_calls = 0

    def OrthogonalizeViewUp(self):  # noqa: N802 - VTK 命名
        self.orthogonalize_calls += 1

    def GetParallelProjection(self):  # noqa: N802
        return False

    def GetParallelScale(self):  # noqa: N802
        return 1.0

    def SetParallelProjection(self, flag):  # noqa: N802
        self.parallel_projection = bool(flag)

    def SetParallelScale(self, scale):  # noqa: N802
        self.parallel_scale = float(scale)


class _FakeRenderer:
    def __init__(self) -> None:
        self.clipping_calls = 0

    def ResetCameraClippingRange(self):  # noqa: N802 - VTK 命名
        self.clipping_calls += 1


class _FakePlotter:
    def __init__(self, surface_ref: BuiltinSurface3D) -> None:
        self.camera = _FakeCamera()
        self.renderer = _FakeRenderer()
        self.render_calls = 0
        self.reset_camera_calls = 0
        self._surface_ref = surface_ref

    def _fit(self):
        shape = tuple(int(v) for v in (self._surface_ref.geometry.shape or (1, 1, 1)))
        focal = tuple((n - 1) / 2.0 for n in shape)
        distance = 2.5 * float(max(max(n - 1, 1) for n in shape))
        return focal, distance

    def reset_camera(self):
        self.reset_camera_calls += 1
        focal, distance = self._fit()
        self.camera.focal_point = focal
        self.camera.distance = distance
        self.camera.position = (focal[0], focal[1], focal[2] + distance)

    def render(self):
        self.render_calls += 1


class _FakeSession:
    def __init__(self) -> None:
        self.calls = []

    def render(self, data, levels, opac_mode, **kwargs):
        self.calls.append((np.asarray(data).shape, tuple(levels), opac_mode, dict(kwargs)))


def _enable_native(surface: BuiltinSurface3D, *, framing: bool = True):
    session = _FakeSession()
    plotter = _FakePlotter(surface) if framing else None
    surface.native_backend = True
    surface.volume_session = session
    surface.plotter = plotter
    return session, plotter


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
        return replace(snapshot, page_id=page_id or "p-volume")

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


class _VolumeProvider:
    page_kind = "probe:vol3d"
    display_name = "probe vol3d"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats = ()

    def __init__(self) -> None:
        self.compute_calls = 0
        self.controllers = []

    def create_initial_params(self, init_args, ctx):
        return dict(init_args or {})

    def compute_render_model(self, page, data, cancel):
        self.compute_calls += 1
        snapshot = data.capture_view_data(page_id=page.page_id, scope="displayed_current")
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        metadata = dict(getattr(snapshot, "metadata", None) or {})
        if isinstance(params, Mapping) and isinstance(params.get("camera_pose"), Mapping):
            metadata["camera_pose"] = dict(params["camera_pose"])
        return replace(snapshot, metadata=metadata)

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        controller = FakeViewController(view_id, page, parent_widget)
        self.controllers.append(controller)
        return controller

    def serialize_page(self, page):
        return {}

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        raise RuntimeError("probe export not implemented")


# --------------------------------------------------------------------------- 「处理分析」子菜单


def _menu_action(text, data=None):
    action = QAction(text, None)
    if data is not None:
        action.setData(data)
    return action


class ContextSubmenuTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.data = _FakeDataService()
        self.workspace = _FakeWorkspace()
        self.kernel.activate(
            ContribPlugin(service_id=CORE_DATA, service_impl=self.data),
            plugin_id="probe.menu.data",
        )
        self.kernel.activate(
            ContribPlugin(service_id=CORE_WORKSPACE, service_impl=self.workspace),
            plugin_id="probe.menu.workspace",
        )
        self.kernel.activate(
            ContribPlugin(
                page_types=[
                    FakePageProvider("builtin:home", surface_kind="2d", model=make_map_snapshot()),
                    FakePageProvider("builtin:energy_dos", surface_kind="2d", model=make_map_snapshot()),
                ]
            ),
            plugin_id="probe.menu.pages",
        )
        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)

    def _attach(self, view_id, page_id, kind, params=None):
        page = make_page(page_id, kind, "probe.menu.pages", source_id="src-1")
        if params is not None:
            page = replace(page, provenance={"params": dict(params)})
        self.workspace.pages[page_id] = page
        self.canvas.attach_view(view_id, page, QWidget())
        return self.canvas._views[view_id]

    def _contribute_analysis(self, *, when=None):
        def _activate(ctx):
            ctx.contribute(
                EXT_UI_SLOTS,
                SlotContribution(
                    item_id="probe:menu.root",
                    slot_id="canvas.context_menu",
                    order=1.0,
                    action_factory=lambda _ctx: _menu_action("顶层项", "root"),
                ),
            )
            for item_id, order, label in (
                ("probe:menu.dos", 10.0, "能级态密度"),
                ("probe:menu.edc", 20.0, "EDC 瀑布图"),
                ("probe:menu.second", 40.0, "二阶导"),
            ):
                ctx.contribute(
                    EXT_UI_SLOTS,
                    SlotContribution(
                        item_id=item_id,
                        slot_id="canvas.context_menu",
                        anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
                        order=order,
                        when=when,
                        action_factory=lambda _ctx, text=label: _menu_action(text, text),
                    ),
                )

        self.kernel.activate(ContribPlugin(on_activate=_activate), plugin_id="probe.menu.items")

    def test_analysis_submenu_is_real_qmenu_with_stable_order(self):
        self._contribute_analysis()
        attached = self._attach("v-home", "p-home", "builtin:home")
        menu = self.canvas.build_canvas_context_menu(attached)
        texts = [action.text() for action in menu.actions()]
        self.assertIn("顶层项", texts)
        self.assertIn("处理分析", texts)
        self.assertNotIn("能级态密度", texts)
        self.assertNotIn("EDC 瀑布图", texts)
        analysis_action = next(action for action in menu.actions() if action.text() == "处理分析")
        submenu = analysis_action.menu()
        self.assertIsInstance(submenu, QMenu)
        self.assertEqual(submenu.title(), "处理分析")
        self.assertEqual(
            [action.text() for action in submenu.actions()],
            ["能级态密度", "EDC 瀑布图", "二阶导"],
        )

    def test_analysis_submenu_is_omitted_when_no_action_available(self):
        self._contribute_analysis(when=VisibilityPredicate(page_kinds=("builtin:home",)))
        attached = self._attach("v-dos", "p-dos", "builtin:energy_dos")
        menu = self.canvas.build_canvas_context_menu(attached)
        texts = [action.text() for action in menu.actions()]
        self.assertNotIn("处理分析", texts)
        self.assertNotIn("能级态密度", texts)
        self.assertNotIn("EDC 瀑布图", texts)
        self.assertNotIn("二阶导", texts)
        self.assertIn("顶层项", texts)

    def test_factory_returning_none_does_not_create_empty_submenu(self):
        def _activate(ctx):
            ctx.contribute(
                EXT_UI_SLOTS,
                SlotContribution(
                    item_id="probe:menu.none",
                    slot_id="canvas.context_menu",
                    anchor=AnchorSpec(relative_to="anchor:ctx.analysis_submenu", position="after"),
                    order=10.0,
                    action_factory=lambda _ctx: None,
                ),
            )

        self.kernel.activate(ContribPlugin(on_activate=_activate), plugin_id="probe.menu.none")
        attached = self._attach("v-none", "p-none", "builtin:home")
        menu = self.canvas.build_canvas_context_menu(attached)
        self.assertNotIn("处理分析", [action.text() for action in menu.actions()])

    def test_context_fields_are_populated_for_predicates(self):
        seen = []

        class _Recorder:
            def matches(self, context):
                seen.append(context)
                return True

        def _activate(ctx):
            ctx.contribute(
                EXT_UI_SLOTS,
                SlotContribution(
                    item_id="probe:menu.ctx",
                    slot_id="canvas.context_menu",
                    order=5.0,
                    when=_Recorder(),
                    action_factory=lambda _ctx: _menu_action("上下文探测", "ctx"),
                ),
            )

        self.kernel.activate(ContribPlugin(on_activate=_activate), plugin_id="probe.menu.ctx")
        self.workspace.view_count = 3
        self.workspace.return_3d_page = "p-3d-source"
        self.data.axes = (
            AxisSpec("t", "t", "fs", np.linspace(0.0, 4.0, 5), True, True),
        )
        attached = self._attach(
            "v-ctx", "p-ctx", "builtin:home", params={"slice_axis": 2, "axis_index": 1}
        )
        menu = self.canvas.build_canvas_context_menu(attached)
        self.assertIn("上下文探测", [action.text() for action in menu.actions()])
        self.assertTrue(seen)
        context = seen[-1]
        self.assertIsInstance(context, WorkspaceContext)
        self.assertEqual(context.view_kind, "2d")
        self.assertEqual(context.page_kind, "builtin:home")
        self.assertEqual(dict(context.page_params), {"slice_axis": 2, "axis_index": 1})
        self.assertEqual(context.view_count, 3)
        self.assertEqual(context.scan_frames, 5)
        self.assertEqual(context.return_3d_page_id, "p-3d-source")
        self.assertEqual(context.active_tool_ids, ())


# --------------------------------------------------------------------------- 工具切换事件


class ToolChangedEventTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        from tests.builtin.test_canvas_helpers import RecordingTool

        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.tool_a = RecordingTool("tool-a")
        self.tool_b = RecordingTool("tool-b")
        self.provider = FakePageProvider("probe:2d", surface_kind="2d", model=make_map_snapshot())
        self.kernel.activate(
            ContribPlugin(
                page_types=[self.provider],
                canvas_tools=[
                    ToolProvider(self.tool_a, owner_plugin_id="probe.tools"),
                    ToolProvider(self.tool_b, owner_plugin_id="probe.tools"),
                ],
            ),
            plugin_id="probe.tools",
        )
        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.events = []
        self.canvas_instance.context.subscribe(
            EVENT_CANVAS_TOOL_CHANGED, lambda payload: self.events.append(dict(payload))
        )
        self.page = make_page("p-tool", "probe:2d", "probe.tools")
        self.canvas.attach_view("v-tool", self.page, QWidget())

    def test_tool_changed_event_published_on_activate_preempt_and_deactivate(self):
        self.assertTrue(self.canvas.activate_tool("v-tool", "tool-a"))
        self.assertEqual(
            self.events[-1],
            {"view_id": "v-tool", "tool_id": "tool-a", "active": True},
        )
        self.assertTrue(self.canvas.activate_tool("v-tool", "tool-b"))
        self.assertIn(
            {"view_id": "v-tool", "tool_id": "tool-a", "active": False},
            self.events,
        )
        self.assertEqual(
            self.events[-1],
            {"view_id": "v-tool", "tool_id": "tool-b", "active": True},
        )
        self.canvas.deactivate_tool("v-tool", reason="esc")
        self.assertEqual(
            self.events[-1],
            {"view_id": "v-tool", "tool_id": "tool-b", "active": False},
        )
        count = len(self.events)
        self.canvas.deactivate_tool("v-tool", reason="esc")
        self.assertEqual(len(self.events), count)

    def test_tool_changed_event_published_on_focus_loss_and_detach(self):
        self.assertTrue(self.canvas.activate_tool("v-tool", "tool-a"))
        self.canvas.set_view_focused("v-tool", False)
        self.assertEqual(
            self.events[-1],
            {"view_id": "v-tool", "tool_id": "tool-a", "active": False},
        )
        self.assertTrue(self.canvas.activate_tool("v-tool", "tool-a"))
        self.canvas.detach_view("v-tool", reason="view_closed")
        self.assertEqual(
            self.events[-1],
            {"view_id": "v-tool", "tool_id": "tool-a", "active": False},
        )


# --------------------------------------------------------------------------- 相机（G3-004/005/006）


class CameraServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.data = _FakeDataService()
        self.workspace = _FakeWorkspace()
        self.provider = _VolumeProvider()
        self.kernel.activate(
            ContribPlugin(service_id=CORE_DATA, service_impl=self.data),
            plugin_id="probe.cam.data",
        )
        self.kernel.activate(
            ContribPlugin(service_id=CORE_WORKSPACE, service_impl=self.workspace),
            plugin_id="probe.cam.workspace",
        )
        self.kernel.activate(
            ContribPlugin(page_types=[self.provider]),
            plugin_id="probe.cam.pages",
        )
        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.camera_events = []
        self.canvas_instance.context.subscribe(
            CANVAS_CAMERA_CHANGED_TOPIC,
            lambda payload: self.camera_events.append(dict(payload)),
        )

    def _attach(self, view_id="v-cam", page_id="p-cam", *, source_id="src-1", params=None):
        page = make_page(page_id, "probe:vol3d", "probe.cam.pages", source_id=source_id)
        if params is not None:
            page = replace(page, provenance={"params": dict(params)})
        self.workspace.pages[page_id] = page
        self.canvas.attach_view(view_id, page, QWidget())
        return self.canvas._views[view_id]

    def test_reset_view_camera_restores_default_pose_reframes_and_resets_clipping(self):
        attached = self._attach()
        surface = attached.surface
        session, plotter = _enable_native(surface)
        # 先把相机挪到一个非默认姿态。
        plotter.camera.position = (50.0, -30.0, 20.0)
        plotter.camera.up = (0.0, 1.0, 0.0)
        plotter.render_calls = 0
        plotter.reset_camera_calls = 0
        plotter.renderer.clipping_calls = 0
        compute_before = self.provider.compute_calls
        session_before = len(session.calls)
        self.camera_events.clear()
        self.canvas.reset_view_camera("v-cam")
        self.assertEqual(self.provider.compute_calls, compute_before)
        self.assertEqual(len(session.calls), session_before)
        self.assertEqual(plotter.reset_camera_calls, 1)
        self.assertEqual(plotter.render_calls, 1)
        self.assertGreaterEqual(plotter.renderer.clipping_calls, 1)
        pose = pose_from_vectors(plotter.camera.position, plotter.camera.focal_point, plotter.camera.up)
        self.assertAlmostEqual(pose.azimuth % 360.0, DEFAULT_AZIMUTH % 360.0, places=5)
        self.assertAlmostEqual(pose.elevation, DEFAULT_ELEVATION, places=5)
        self.assertAlmostEqual(pose.roll, DEFAULT_ROLL, places=5)
        self.assertAlmostEqual(pose.distance, 2.5 * 5.0, places=5)
        self.assertTrue(self.camera_events)
        self.assertEqual(self.camera_events[-1]["view_id"], "v-cam")
        self.assertAlmostEqual(
            float(self.camera_events[-1]["pose"]["azimuth"]) % 360.0,
            DEFAULT_AZIMUTH % 360.0,
            places=4,
        )

    def test_lightweight_camera_pose_updates_camera_once_without_recompute(self):
        attached = self._attach()
        surface = attached.surface
        session, plotter = _enable_native(surface)
        self.canvas.reset_view_camera("v-cam")
        compute_before = self.provider.compute_calls
        capture_before = self.data.capture_calls
        session_before = len(session.calls)
        render_before = plotter.render_calls
        clipping_before = plotter.renderer.clipping_calls
        volume_before = surface.volume_render_count
        self.camera_events.clear()
        result = self.canvas.set_view_camera_pose(
            "v-cam",
            {"azimuth": 120.0, "elevation": 30.0, "roll": 15.0, "distance": 250.0},
        )
        self.assertIsNotNone(result)
        self.assertAlmostEqual(float(result["azimuth"]) % 360.0, 120.0, places=4)
        self.assertAlmostEqual(float(result["elevation"]), 30.0, places=4)
        self.assertAlmostEqual(float(result["roll"]), 15.0, places=4)
        self.assertAlmostEqual(float(result["distance"]), 250.0, places=4)
        # 只更新相机，不重算渲染模型、不抓取数据、不重建体素。
        self.assertEqual(self.provider.compute_calls, compute_before)
        self.assertEqual(self.data.capture_calls, capture_before)
        self.assertEqual(len(session.calls), session_before)
        self.assertEqual(surface.volume_render_count, volume_before)
        self.assertEqual(plotter.render_calls, render_before + 1)
        self.assertGreater(plotter.renderer.clipping_calls, clipping_before)
        self.assertTrue(self.camera_events)
        self.assertEqual(self.camera_events[-1]["view_id"], "v-cam")
        # 支持按字段合并：只改方位角时其余字段保留当前精确读数。
        merged = self.canvas.set_view_camera_pose("v-cam", {"azimuth": 60.0})
        self.assertAlmostEqual(float(merged["azimuth"]) % 360.0, 60.0, places=4)
        self.assertAlmostEqual(float(merged["elevation"]), 30.0, places=4)
        self.assertAlmostEqual(float(merged["distance"]), 250.0, places=4)
        self.assertEqual(self.provider.compute_calls, compute_before)

    def test_camera_sink_requires_focused_view_and_matching_page_binding(self):
        attached_a = self._attach("v-a", "p-a")
        attached_b = self._attach("v-b", "p-b")
        _enable_native(attached_a.surface)
        _enable_native(attached_b.surface)
        self.canvas.set_view_focused("v-a", True)
        self.canvas.set_view_focused("v-b", False)
        self.camera_events.clear()
        # 非聚焦视图的相机事件不得回写卡片。
        attached_b.surface._notify_native_camera()
        self.assertEqual(self.camera_events, [])
        # 聚焦且页面绑定一致 → 回读卡片（保留增强）。
        attached_a.surface._notify_native_camera()
        self.assertEqual(len(self.camera_events), 1)
        self.assertEqual(self.camera_events[-1]["view_id"], "v-a")
        self.assertIn("azimuth", self.camera_events[-1]["pose"])
        # 聚焦视图的页面绑定已变化（旧页迟到事件）不得回写。
        self.camera_events.clear()
        attached_a.page = replace(attached_a.page, page_id="p-stale")
        attached_a.surface._notify_native_camera()
        self.assertEqual(self.camera_events, [])

    def test_camera_is_persisted_on_blur_switch_and_detach_without_recompute(self):
        attached = self._attach("v-p", "p-persist")
        _enable_native(attached.surface)
        self.canvas.set_view_camera_pose(
            "v-p", {"azimuth": 90.0, "elevation": 25.0, "roll": 0.0, "distance": 180.0}
        )
        self.workspace.update_calls.clear()
        # 视图失焦：写回页面参数，recompute=False。
        self.canvas.set_view_focused("v-p", True)
        self.canvas.set_view_focused("v-p", False)
        self.assertEqual(len(self.workspace.update_calls), 1)
        page_id, payload, recompute = self.workspace.update_calls[-1]
        self.assertEqual(page_id, "p-persist")
        self.assertIs(recompute, False)
        self.assertAlmostEqual(payload["camera_pose"]["azimuth"] % 360.0, 90.0, places=4)
        # 再次失焦不重复写回。
        self.canvas.set_view_focused("v-p", False)
        self.assertEqual(len(self.workspace.update_calls), 1)

        # 换页（同一视图重新绑定新页）：先持久化旧页相机。
        self.canvas.set_view_camera_pose("v-p", {"azimuth": 135.0})
        self.workspace.update_calls.clear()
        new_page = make_page("p-next", "probe:vol3d", "probe.cam.pages", source_id="src-1")
        self.canvas.attach_view("v-p", new_page, QWidget())
        self.assertEqual(len(self.workspace.update_calls), 1)
        page_id, payload, recompute = self.workspace.update_calls[-1]
        self.assertEqual(page_id, "p-persist")
        self.assertIs(recompute, False)
        self.assertAlmostEqual(payload["camera_pose"]["azimuth"] % 360.0, 135.0, places=4)

        # 换源：notify_page_updated 的源标识变化前持久化旧页相机。
        attached_next = self.canvas._views["v-p"]
        _enable_native(attached_next.surface)
        self.canvas.set_view_camera_pose("v-p", {"azimuth": 170.0})
        self.workspace.update_calls.clear()
        switched = replace(new_page, source_id="src-2")
        self.canvas.notify_page_updated(switched, recompute=False)
        self.assertEqual(len(self.workspace.update_calls), 1)
        page_id, payload, recompute = self.workspace.update_calls[-1]
        self.assertEqual(page_id, "p-next")
        self.assertIs(recompute, False)
        self.assertAlmostEqual(payload["camera_pose"]["azimuth"] % 360.0, 170.0, places=4)

        # 解绑视图：卸载前持久化相机。
        self.canvas.set_view_camera_pose("v-p", {"azimuth": 200.0})
        self.workspace.update_calls.clear()
        self.canvas.detach_view("v-p", reason="view_closed")
        self.assertEqual(len(self.workspace.update_calls), 1)
        page_id, payload, recompute = self.workspace.update_calls[-1]
        self.assertEqual(page_id, "p-next")
        self.assertIs(recompute, False)
        self.assertAlmostEqual(payload["camera_pose"]["azimuth"] % 360.0, 200.0, places=4)


# --------------------------------------------------------------------------- Esc 两级退出


class _PopupController:
    def __init__(self) -> None:
        self.popup = QLabel()
        self.popup.hide()


class _PopupManager:
    def __init__(self) -> None:
        self.controller = _PopupController()


class _PopupTool:
    tool_id = "popup-tool"
    exclusivity_group = "pointer_tool"
    owner_plugin_id = "probe.popup"

    def __init__(self) -> None:
        self.deactivated = []
        self.events = []

    def on_activate(self, view_id):
        return None

    def on_deactivate(self, view_id, reason="preempted"):
        self.deactivated.append((view_id, reason))

    def on_pointer_event(self, event):
        self.events.append(event)
        return EventAction.PASS_THROUGH


class _PopupProvider:
    tool_id = "popup-tool"
    title = "popup tool"
    anchor_id = None
    owner_plugin_id = "probe.popup"

    def __init__(self) -> None:
        self.manager = _PopupManager()
        self.tool = _PopupTool()


class _EscapeHookTool(_PopupTool):
    tool_id = "hook-tool"

    def __init__(self) -> None:
        super().__init__()
        self.hook_result = False

    def handle_escape(self, view_id):
        return self.hook_result


class EscapeTwoLevelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.provider = FakePageProvider("probe:2d", surface_kind="2d", model=make_map_snapshot())
        self.popup_provider = _PopupProvider()
        self.hook_provider = _PopupProvider()
        self.hook_provider.tool_id = "hook-tool"
        self.hook_provider.tool = _EscapeHookTool()
        self.kernel.activate(
            ContribPlugin(
                page_types=[self.provider],
                canvas_tools=[self.popup_provider, self.hook_provider],
            ),
            plugin_id="probe.escape",
        )
        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.page = make_page("p-esc", "probe:2d", "probe.escape")
        self.canvas.attach_view("v-esc", self.page, QWidget())
        self.surface = self.canvas._views["v-esc"].surface
        self.widget = self.surface.widget()

    def _escape(self):
        event = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        return event, self.surface._filter_qt_event(self.widget, event)

    def test_escape_closes_visible_popup_then_leaves_tool_then_unconsumed(self):
        self.assertTrue(self.canvas.activate_tool("v-esc", "popup-tool"))
        tool = self.popup_provider.tool
        popup = self.popup_provider.manager.controller.popup
        popup.show()
        self.assertTrue(popup.isVisible())
        _event, consumed = self._escape()
        self.assertTrue(consumed)
        self.assertFalse(popup.isVisible())
        self.assertIs(self.canvas.active_tool("v-esc"), tool)
        # 第二次 Esc：浮窗不可见 → 退出工具。
        _event, consumed = self._escape()
        self.assertTrue(consumed)
        self.assertIsNone(self.canvas.active_tool("v-esc"))
        self.assertEqual(tool.deactivated[-1], ("v-esc", "esc"))
        # 无活动工具时 Esc 不被消费。
        _event, consumed = self._escape()
        self.assertFalse(consumed)
        self.assertEqual(len(tool.deactivated), 1)

    def test_tool_escape_hook_can_consume_escape_without_deactivating(self):
        self.assertTrue(self.canvas.activate_tool("v-esc", "hook-tool"))
        tool = self.hook_provider.tool
        tool.hook_result = True
        _event, consumed = self._escape()
        self.assertTrue(consumed)
        self.assertIs(self.canvas.active_tool("v-esc"), tool)
        tool.hook_result = False
        _event, consumed = self._escape()
        self.assertTrue(consumed)
        self.assertIsNone(self.canvas.active_tool("v-esc"))
        self.assertEqual(tool.deactivated[-1], ("v-esc", "esc"))

    def test_3d_surface_escape_unconsumed_without_active_tool(self):
        provider3d = FakePageProvider(
            "probe:vol-esc", surface_kind="3d", model_factory=lambda page: make_volume_snapshot()
        )
        self.kernel.activate(
            ContribPlugin(page_types=[provider3d]), plugin_id="probe.escape3d"
        )
        self.canvas.attach_view(
            "v-esc3", make_page("p-esc3", "probe:vol-esc", "probe.escape3d"), QWidget()
        )
        surface3d = self.canvas._views["v-esc3"].surface
        event = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        self.assertFalse(surface3d._filter_qt_event(surface3d.widget(), event))


# --------------------------------------------------------------------------- 显示坐标入口


class ShowAxesEntryTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.provider = FakePageProvider(
            "probe:vol3d", surface_kind="3d", model=make_volume_snapshot()
        )
        self.kernel.activate(
            ContribPlugin(page_types=[self.provider]), plugin_id="probe.axes.pages"
        )
        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.events = []
        self.canvas_instance.context.subscribe(
            CANVAS_SHOW_AXES_CHANGED_TOPIC, lambda payload: self.events.append(dict(payload))
        )
        self.canvas.attach_view(
            "v-axes", make_page("p-axes", "probe:vol3d", "probe.axes.pages"), QWidget()
        )

    def _contribution(self):
        return next(
            item
            for item in self.canvas_instance.context.contributions(EXT_UI_SLOTS)
            if getattr(item, "item_id", "") == "anchor:tool.axes"
        )

    def test_axes_toggle_contribution_is_visible_only_on_3d_views(self):
        # 「显示坐标」只在 3D 视图出现：2D 切片页、1D 曲线页与自定义页全部移除。
        item = self._contribution()
        self.assertEqual(item.slot_id, "canvas.floating_toolbar")
        self.assertIs(item.widget_factory, __import__(
            "bandscope.builtin.canvas.context_menu", fromlist=["create_axes_toggle_widget"]
        ).create_axes_toggle_widget)
        self.assertIsNone(getattr(item.widget_factory, "__closure__", None))
        for context in (
            WorkspaceContext(view_kind="3d", page_kind="builtin:home", has_source=True),
            WorkspaceContext(
                view_kind="3d",
                page_kind="builtin:home",
                has_source=True,
                page_params={"slice_axis": 2},
            ),
        ):
            self.assertTrue(item.when.matches(context), context)
        for context in (
            WorkspaceContext(view_kind="2d", page_kind="builtin:home", has_source=True),
            WorkspaceContext(view_kind="1d", page_kind="builtin:generic_curve", has_source=True),
            WorkspaceContext(
                view_kind="custom", page_kind="builtin:curve_comparison_1d", has_source=True
            ),
            WorkspaceContext(view_kind="empty", page_kind=""),
            WorkspaceContext(),
        ):
            self.assertFalse(item.when.matches(context), context)

    def test_toolbar_button_toggles_focused_view_only(self):
        item = self._contribution()
        parent = QWidget()
        button = item.widget_factory(parent, self.canvas_instance.context)
        self.assertEqual(button.accessibleName(), "显示坐标")
        self.assertEqual(button.toolTip(), "显示坐标")
        self.assertTrue(button.isCheckable())
        self.assertTrue(button.isChecked())
        self.assertTrue(self.canvas.show_3d_axes())
        surface = self.canvas._views["v-axes"].surface
        self.assertTrue(surface.show_axes)
        # 没有聚焦视图：按钮不改动任何状态，并回到服务里的真实状态。
        button.setChecked(False)
        self.assertTrue(button.isChecked())
        self.assertTrue(surface.show_axes)
        self.assertEqual(self.events, [])
        # 聚焦后只改该视图；全局默认值与其它视图都不动。
        self.canvas.set_view_focused("v-axes", True)
        button.setChecked(False)
        self.assertFalse(button.isChecked())
        self.assertFalse(surface.show_axes)
        self.assertTrue(self.canvas.show_3d_axes())
        self.assertEqual(self.events[-1], {"show": False, "view_id": "v-axes"})
        # 外部入口改同一视图的状态时按钮同步。
        self.canvas.set_view_axes("v-axes", True)
        self.assertTrue(button.isChecked())
        self.assertTrue(surface.show_axes)
        # 全局默认值变化不影响已打开视图的按钮状态。
        self.canvas.set_show_3d_axes(False)
        self.assertTrue(button.isChecked())
        self.assertTrue(surface.show_axes)
        # 视图失焦：按钮同步到「没有聚焦视图」时的默认值。
        self.canvas.set_view_focused("v-axes", False)
        self.assertFalse(button.isChecked())


# --------------------------------------------------------------------------- 3D 裁剪子页相机继承


class CropCameraInheritanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def test_native_box_projection_dimming_and_cleanup(self):
        import vtk
        from unittest import mock
        from types import SimpleNamespace
        from bandscope.contracts.canvas import Box3D, Label3D, OverlayStyle

        surface = BuiltinSurface3D(view_id="boxes")
        self.addCleanup(surface.dispose)
        surface.set_render_model(make_volume_snapshot(shape=(6, 5, 4)))
        surface.geometry.set_render_domain((0, 5, 0, 4, 0, 3), (1, 2, 3))
        renderer = vtk.vtkRenderer()
        window = vtk.vtkRenderWindow()
        window.AddRenderer(renderer)
        plotter = SimpleNamespace(renderer=renderer, ren_win=window)
        volume = vtk.vtkVolume()
        original = vtk.vtkPiecewiseFunction()
        original.AddPoint(1, 1)
        volume.GetProperty().SetScalarOpacity(original)
        axes = surface.geometry.axes_values
        bounds = tuple((axis[1], axis[-1]) for axis in axes)
        with mock.patch.object(surface, "plotter", plotter), mock.patch.object(
            surface, "volume_session", SimpleNamespace(volume=volume)
        ):
            surface._overlay_items = (
                Box3D("box", bounds, style=OverlayStyle(dim_volume=True)),
                Label3D("id", tuple(a[1] for a in axes), "Z1"),
            )
            surface._sync_native_boxes()
            layer = surface._box_renderer
            self.assertEqual(layer.GetViewProps().GetNumberOfItems(), 2)
            self.assertEqual(layer.GetActiveCamera(), renderer.GetActiveCamera())
            poly = vtk.vtkPolyData()
            surface._box_props[Box3D, "box"].GetPolyData(poly)
            np.testing.assert_allclose(poly.GetBounds(), (1, 5, 2, 8, 3, 9))
            self.assertAlmostEqual(volume.GetProperty().GetScalarOpacity().GetValue(1), 0.15)
            surface._overlay_items = ()
            surface._sync_native_boxes()
            self.assertFalse(window.HasRenderer(layer))
            self.assertEqual(volume.GetProperty().GetScalarOpacity(), original)

    def _surface_with_inherited(self, shape, inherited, *, page_id="p-child"):
        surface = BuiltinSurface3D(view_id="v-inherit")
        self.addCleanup(surface.dispose)
        surface.set_page_context(page_id)
        surface.set_render_model(make_volume_snapshot(shape=shape))
        session, plotter = _enable_native(surface)
        surface.set_inherit_camera_snapshot(inherited)
        surface.refresh_axis_titles()
        return surface, plotter, session

    def _parent_snapshot(self):
        parent = BuiltinSurface3D(view_id="v-parent")
        self.addCleanup(parent.dispose)
        parent.set_page_context("p-parent")
        parent.set_render_model(make_volume_snapshot(shape=(6, 5, 4)))
        _session, plotter = _enable_native(parent)
        parent.refresh_axis_titles()
        parent.apply_camera_pose(
            {"azimuth": 120.0, "elevation": 30.0, "roll": 15.0, "distance": 250.0}
        )
        snapshot = parent.camera_snapshot()
        self.assertIsNotNone(snapshot)
        self.assertEqual(set(snapshot), {
            "position", "focal_point", "view_up", "parallel_projection",
            "parallel_scale", "bounds",
        })
        return snapshot

    def test_same_bounds_reuses_parent_camera_pose_and_clipping(self):
        inherited = self._parent_snapshot()
        surface, plotter, _session = self._surface_with_inherited((6, 5, 4), inherited)
        self.assertEqual(plotter.reset_camera_calls, 0)
        np.testing.assert_allclose(plotter.camera.position, inherited["position"], atol=1e-6)
        np.testing.assert_allclose(plotter.camera.focal_point, inherited["focal_point"], atol=1e-6)
        np.testing.assert_allclose(plotter.camera.up, inherited["view_up"], atol=1e-6)
        self.assertGreaterEqual(plotter.renderer.clipping_calls, 1)
        self.assertTrue(surface._camera_initialized)
        self.assertIsNone(surface._pending_inherited_camera)

    def test_different_bounds_keeps_direction_and_reframes_to_new_body(self):
        inherited = self._parent_snapshot()
        surface, plotter, _session = self._surface_with_inherited((4, 3, 2), inherited)
        self.assertEqual(plotter.reset_camera_calls, 1)
        expected_focal = ((4 - 1) / 2.0, (3 - 1) / 2.0, (2 - 1) / 2.0)
        np.testing.assert_allclose(plotter.camera.focal_point, expected_focal, atol=1e-9)
        expected_distance = 2.5 * 3.0
        actual = pose_from_vectors(plotter.camera.position, plotter.camera.focal_point, plotter.camera.up)
        self.assertAlmostEqual(actual.distance, expected_distance, places=5)
        parent_position = np.asarray(inherited["position"], dtype=float)
        parent_focal = np.asarray(inherited["focal_point"], dtype=float)
        parent_direction = (parent_position - parent_focal) / np.linalg.norm(parent_position - parent_focal)
        actual_direction = (
            np.asarray(plotter.camera.position, dtype=float) - expected_focal
        )
        actual_direction = actual_direction / np.linalg.norm(actual_direction)
        np.testing.assert_allclose(actual_direction, parent_direction, atol=1e-6)
        np.testing.assert_allclose(plotter.camera.up, inherited["view_up"], atol=1e-6)
        self.assertGreaterEqual(plotter.renderer.clipping_calls, 1)

    def test_service_consumes_inherit_camera_from_page_params_once(self):
        inherited = self._parent_snapshot()
        kernel = HarnessKernel()
        install_harness_extension_owners(kernel)
        self.addCleanup(kernel.shutdown)
        data = _FakeDataService()
        workspace = _FakeWorkspace()
        provider = _VolumeProvider()
        kernel.activate(
            ContribPlugin(service_id=CORE_DATA, service_impl=data), plugin_id="probe.inh.data"
        )
        kernel.activate(
            ContribPlugin(service_id=CORE_WORKSPACE, service_impl=workspace),
            plugin_id="probe.inh.workspace",
        )
        kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id="probe.inh.pages"
        )
        kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        canvas = kernel.service(CORE_CANVAS)
        page = replace(
            make_page("p-crop", "probe:vol3d", "probe.inh.pages", source_id="src-1"),
            provenance={"params": {"inherit_camera_from": inherited}},
        )
        workspace.pages["p-crop"] = page
        canvas.attach_view("v-crop", page, QWidget())
        attached = canvas._views["v-crop"]
        surface = attached.surface
        _session, plotter = _enable_native(surface)
        # 首次原生出图消费继承快照。
        canvas.refresh_view("v-crop")
        self.assertTrue(attached.inherit_camera_consumed)
        np.testing.assert_allclose(plotter.camera.position, inherited["position"], atol=1e-6)
        np.testing.assert_allclose(plotter.camera.focal_point, inherited["focal_point"], atol=1e-6)
        self.assertIsNone(surface._pending_inherited_camera)
        # 后续刷新不再重复应用继承快照（已消费一次）。
        plotter.camera.position = (11.0, -4.0, 7.0)
        plotter.camera.up = (0.0, 0.0, 1.0)
        canvas.refresh_view("v-crop")
        np.testing.assert_allclose(plotter.camera.position, (11.0, -4.0, 7.0), atol=1e-9)


# --------------------------------------------------------------------------- 切片定位器服务方法


def _locator_scene(page_id, *, axis=2, low=-0.5, up=0.5):
    volume = np.zeros((6, 7, 8), dtype=np.float32)
    volume[1:4, 1:5, 2:6] = 1.0
    space = AxisSpace("E", np.linspace(-1.0, 1.0, 8), unit="eV")
    interval = space.as_interval(low=low, up=up, locked=False)
    return SliceLocatorScene(
        page_id=page_id,
        axis=axis,
        space=space,
        interval=interval,
        volume=volume,
        display=((0.0, 0.5, 1.0), "viridis", "mean"),
        include_zero=False,
        flip_desired=False,
        exact=True,
        data_key="probe-locator",
    )


class SliceLocatorServiceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.canvas_instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.parent = QWidget()
        self.parent.resize(600, 400)
        self.parent.show()
        self.addCleanup(self.parent.deleteLater)
        provider = FakePageProvider("probe:locator2d", surface_kind="2d", model=make_map_snapshot())
        provider.slice_locator_scene = lambda page, data: _locator_scene(page.page_id)
        self.kernel.activate(
            ContribPlugin(page_types=[provider]), plugin_id="probe.locator.pages"
        )
        self.page = make_page("p-locator", "probe:locator2d", "probe.locator.pages")
        self.canvas.attach_view("v-loc", self.page, self.parent)
        attached = self.canvas._views["v-loc"]
        attached.host.resize(500, 400)
        attached.host.show()
        self.surface = attached.surface
        self.surface.widget().resize(500, 400)
        self.surface.widget().show()
        self.widget = self.surface.slice_locator
        self.widget.reposition()
        self.app.processEvents()
        self.assertTrue(self.widget.scene_ready)

    def test_toggle_slice_locator_switches_collapsed_and_returns_expanded_state(self):
        self.assertFalse(self.widget.collapsed)
        self.assertFalse(self.canvas.toggle_slice_locator("v-loc"))
        self.assertTrue(self.widget.collapsed)
        self.assertTrue(self.canvas.toggle_slice_locator("v-loc"))
        self.assertFalse(self.widget.collapsed)
        self.assertFalse(self.canvas.toggle_slice_locator("missing"))

    def test_toggle_hit_accepts_global_and_parent_coordinates_and_requires_visibility(self):
        self.assertTrue(self.widget.isVisible())
        # 展开态：命中右下角折叠按钮（全局坐标）。
        collapse_center = self.widget._collapse_button_rect().center().toPoint()
        global_pos = self.widget.mapToGlobal(collapse_center)
        self.assertTrue(
            self.canvas.slice_locator_toggle_hit("v-loc", float(global_pos.x()), float(global_pos.y()))
        )
        # 命中不改变状态，切换由 toggle_slice_locator 完成。
        self.assertFalse(self.widget.collapsed)
        # 缩略图主体不命中。
        body_local = self.widget.rect().center()
        body_global = self.widget.mapToGlobal(body_local)
        self.assertFalse(
            self.canvas.slice_locator_toggle_hit("v-loc", float(body_global.x()), float(body_global.y()))
        )
        # 也接受父画布局部坐标。
        parent_pos = self.widget.mapTo(self.parent, collapse_center)
        self.assertTrue(
            self.canvas.slice_locator_toggle_hit("v-loc", float(parent_pos.x()), float(parent_pos.y()))
        )
        # 收起态整个控件都是展开按钮：任意位置命中。
        self.widget.set_collapsed(True)
        self.app.processEvents()
        center = self.widget.mapToGlobal(self.widget.rect().center())
        self.assertTrue(
            self.canvas.slice_locator_toggle_hit("v-loc", float(center.x()), float(center.y()))
        )
        # 定位器不可见时不命中。
        self.widget.hide()
        self.assertFalse(
            self.canvas.slice_locator_toggle_hit("v-loc", float(center.x()), float(center.y()))
        )
        self.assertFalse(self.canvas.slice_locator_toggle_hit("missing", 0.0, 0.0))


if __name__ == "__main__":
    unittest.main()
