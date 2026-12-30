# -*- coding: utf-8 -*-
"""声明式 2D/3D 叠加层引擎：隔离、校验、拾取优先级与零残留。"""
from __future__ import annotations

import unittest
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np

from bandscope.contracts.canvas import (
    Box3D,
    CurveOverlay2D,
    EventAction,
    Handle2D,
    Handle3D,
    ImageOverlay2D,
    Label3D,
    Line2D,
    OverlayStyle,
    ParticleCloud3D,
    Plane3D,
    Point2D,
    Point3D,
    Polygon2D,
    Polyline2D,
    Polyline3D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.errors import ContractError, ErrorCode

from tests.builtin.test_canvas_helpers import (
    RecordingTool,
    ensure_app,
    make_map_snapshot,
    make_press_2d,
    make_press_3d,
    make_volume_snapshot,
)


def assert_overlay_invalid(testcase, fn):
    with testcase.assertRaises(ContractError) as ctx:
        fn()
    testcase.assertIs(ctx.exception.code, ErrorCode.OVERLAY_INVALID)
    return ctx.exception


class OverlayEngineIsolationTests(unittest.TestCase):
    def test_owner_and_layer_isolation_and_z_order(self):
        from bandscope.builtin.canvas.overlays import OverlayEngine

        changes = []
        engine = OverlayEngine(on_changed=changes.append)
        layer_a = engine.acquire("v1", "labels", owner_plugin_id="owner.a", z_order=60)
        layer_b = engine.acquire("v1", "labels", owner_plugin_id="owner.b", z_order=10)
        other_view = engine.acquire("v2", "labels", owner_plugin_id="owner.a", z_order=50)
        self.assertIsNot(layer_a, layer_b)
        self.assertEqual(layer_a.owner_plugin_id, "owner.a")
        self.assertEqual(layer_b.owner_plugin_id, "owner.b")
        layer_a.add(Rect2D("rect-a", 0.0, 0.0, 1.0, 1.0))
        layer_b.add(Rect2D("rect-b", 0.0, 0.0, 2.0, 2.0))
        other_view.add(Point2D("pt-v2", (0.5, 0.5)))
        self.assertEqual([i.id for i in engine.overlays("v1")], ["rect-b", "rect-a"])
        self.assertEqual([i.id for i in engine.overlays("v2")], ["pt-v2"])
        self.assertEqual([i.id for i in engine.overlays_for_owner("v1", "owner.b")], ["rect-b"])
        self.assertEqual(engine.owners_for_view("v1"), ("owner.b", "owner.a"))
        # 同 key 重复 acquire 返回同一图层，只更新 z_order。
        again = engine.acquire("v1", "labels", owner_plugin_id="owner.b", z_order=99)
        self.assertIs(again, layer_b)
        self.assertEqual([i.id for i in engine.overlays("v1")], ["rect-a", "rect-b"])
        # 释放 owner.b 的图层不影响 owner.a。
        layer_b.release()
        self.assertEqual([i.id for i in engine.overlays("v1")], ["rect-a"])
        self.assertEqual([i.id for i in engine.overlays("v2")], ["pt-v2"])
        self.assertIn("v1", changes)
        # 释放后调用一律 overlay_invalid；release 幂等。
        assert_overlay_invalid(self, lambda: layer_b.add(Point2D("x", (0.0, 0.0))))
        assert_overlay_invalid(self, lambda: layer_b.items())
        assert_overlay_invalid(self, lambda: layer_b.clear())
        layer_b.release()
        layer_a.release()
        other_view.release()
        self.assertEqual(engine.overlays("v1"), ())
        self.assertEqual(engine.overlays("v2"), ())

    def test_set_items_is_atomic_and_remove_uses_id_or_hit_id(self):
        from bandscope.builtin.canvas.overlays import OverlayEngine

        engine = OverlayEngine()
        layer = engine.acquire("v", "layer", owner_plugin_id="probe")
        layer.set_items([Point2D("a", (0.0, 0.0)), Handle2D("h1", (1.0, 1.0))])
        self.assertEqual(len(layer.items()), 2)
        assert_overlay_invalid(self, lambda: layer.set_items([Point2D("ok", (0.1, 0.1)), object()]))
        # 失败的 set_items 不得破坏旧内容。
        self.assertEqual([getattr(i, "id", getattr(i, "hit_id", None)) for i in layer.items()], ["a", "h1"])
        layer.remove("a")
        self.assertEqual(len(layer.items()), 1)
        layer.remove("h1")
        self.assertEqual(layer.items(), ())
        # remove 不存在的 ID 不报错。
        layer.remove("missing")
        layer.add(Point2D("p", (0.2, 0.2)))
        layer.clear()
        self.assertEqual(layer.items(), ())

    def test_all_declared_2d_and_3d_primitives_are_accepted(self):
        from bandscope.builtin.canvas.overlays import (
            OVERLAY_TYPES_2D,
            OVERLAY_TYPES_3D,
            OverlayEngine,
        )

        rng = np.random.default_rng(3)
        positions = rng.normal(size=(6, 3)).astype(np.float32)
        items = [
            Point2D("p", (0.1, 0.2)),
            Handle2D("h", (0.1, 0.2)),
            Polyline2D("pl", ((0.0, 0.0), (1.0, 1.0)), closed=True),
            Polygon2D("pg", ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0))),
            Rect2D("r", 0.0, 0.0, 1.0, 1.0),
            Line2D("l", (0.0, 0.0), (1.0, 1.0)),
            Text2D("t", (0.5, 0.5), "hello"),
            CurveOverlay2D("c", np.array([0.0, 1.0, 2.0]), np.array([1.0, 0.0, 1.0])),
            ImageOverlay2D("img", np.zeros((3, 4)), (0.0, 1.0, 0.0, 1.0)),
            Point3D("p3", (0.0, 0.0, 0.0)),
            Handle3D("h3", (0.0, 0.0, 0.0)),
            Polyline3D("pl3", ((0.0, 0.0, 0.0), (1.0, 1.0, 1.0))),
            Box3D("box", ((-1.0, 1.0), (-1.0, 1.0), (0.0, 2.0))),
            Plane3D("plane", (0.0, 0.0, 0.0), (0.0, 0.0, 1.0)),
            Label3D("label", (0.0, 0.0, 0.0), "E0"),
            ParticleCloud3D(
                "cloud",
                positions,
                landing=positions + 0.1,
                scalars=np.linspace(0.0, 1.0, 6),
                alpha=np.linspace(0.1, 0.9, 6),
                size=2.0,
                shape="cube",
            ),
        ]
        self.assertEqual(len(OVERLAY_TYPES_2D), 9)
        self.assertEqual(len(OVERLAY_TYPES_3D), 7)
        self.assertEqual(len(items), len(OVERLAY_TYPES_2D) + len(OVERLAY_TYPES_3D))
        engine = OverlayEngine()
        layer = engine.acquire("v", "all", owner_plugin_id="probe")
        layer.set_items(items)
        self.assertEqual(len(engine.overlays("v")), len(items))
        # 非法输入逐类拒绝。
        bad_items = [
            object(),
            Point2D("", (0.0, 0.0)),
            Point2D("p", (float("nan"), 0.0)),
            Handle2D("h", (0.0, 0.0), hit_radius_px=0.0),
            Polyline2D("pl", ()),
            Polygon2D("pg", ((0.0, 0.0), (1.0, 0.0))),
            Line2D("l", (0.0, 0.0, 0.0), (1.0, 1.0)),
            CurveOverlay2D("c", np.array([0.0, 1.0]), np.array([0.0])),
            ImageOverlay2D("img", np.zeros((2, 2, 2)), (0.0, 1.0, 0.0, 1.0)),
            ImageOverlay2D("img", np.zeros((2, 2)), (0.0, 1.0, 0.0)),
            Handle3D("h3", (0.0, 0.0, 0.0), radius_px=-1.0),
            Box3D("box", ((0.0, 1.0), (0.0, 1.0))),
            Plane3D("plane", (0.0, 0.0, 0.0), (0.0, 0.0, 0.0)),
            ParticleCloud3D("cloud", np.zeros((2, 2))),
            ParticleCloud3D("cloud", np.zeros((2, 3)), alpha=np.zeros((3,))),
            ParticleCloud3D("cloud", np.zeros((2, 3)), landing=np.zeros((3, 3))),
            ParticleCloud3D("cloud", np.zeros((2, 3)), scalars=np.zeros((3,))),
            ParticleCloud3D("cloud", np.zeros((2, 3)), size=0.0),
            ParticleCloud3D("cloud", np.zeros((2, 3)), shape=""),
            Point3D("p3", (0.0, 0.0, 0.0), style="not-style"),
        ]
        for bad in bad_items:
            assert_overlay_invalid(self, lambda bad=bad: layer.add(bad))
        self.assertEqual(len(layer.items()), len(items))

    def test_clear_owner_and_clear_view(self):
        from bandscope.builtin.canvas.overlays import OverlayEngine

        changes = []
        engine = OverlayEngine(on_changed=changes.append)
        a1 = engine.acquire("v1", "a", owner_plugin_id="owner.a")
        a2 = engine.acquire("v2", "a", owner_plugin_id="owner.a")
        b1 = engine.acquire("v1", "b", owner_plugin_id="owner.b")
        b2 = engine.acquire("v2", "b", owner_plugin_id="owner.b")
        for layer, item_id in ((a1, "a1"), (a2, "a2"), (b1, "b1"), (b2, "b2")):
            layer.add(Point2D(item_id, (0.0, 0.0)))
        affected = engine.clear_owner("owner.a")
        self.assertEqual(affected, ("v1", "v2"))
        self.assertEqual([i.id for i in engine.overlays("v1")], ["b1"])
        self.assertTrue(a1.released and a2.released)
        self.assertEqual([i.id for i in engine.overlays("v2")], ["b2"])
        self.assertEqual(engine.clear_owner("nobody"), ())
        removed = engine.clear_view("v2")
        self.assertEqual(removed, 1)
        self.assertEqual(engine.overlays("v2"), ())
        self.assertEqual([i.id for i in engine.overlays("v1")], ["b1"])
        self.assertTrue(b1.owner_plugin_id == "owner.b")
        self.assertEqual(engine.clear_all(), ("v1",))
        self.assertEqual(engine.overlays("v1"), ())
        self.assertTrue(changes)


class Offscreen2DHitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def make_surface(self):
        from bandscope.builtin.canvas.test_surfaces import OffscreenCanvas2DTestSurface

        surface = OffscreenCanvas2DTestSurface(view_id="ov2")
        self.addCleanup(surface.close)
        surface.set_map(make_map_snapshot())
        return surface

    def test_hit_priority_topmost_layer_and_visible(self):
        from bandscope.builtin.canvas.test_surfaces import OffscreenCanvas2DTestSurface

        surface = self.make_surface()
        xs = np.array([0.0, 0.1, 0.4, 1.0])
        ys = np.array([-2.0, -1.0, 0.0, 0.5, 2.0])
        anchor_data = (float(xs[2]), float(ys[2]))
        anchor_vp = surface.map_data_to_viewport(*anchor_data)
        low = surface.overlay_layer("low", z_order=10, owner_plugin_id="probe.low")
        low.add(Point2D("point-low", anchor_data, hit_radius_px=6.0))
        low.add(Rect2D("rect-low", -1.0, -2.0, 1.0, 2.0))
        low.add(
            Polyline2D(
                "poly-low",
                ((float(xs[0]), float(ys[1])), (float(xs[1]), float(ys[1]))),
            )
        )
        low.add(
            Polygon2D(
                "polygon-low",
                ((0.0, 0.0), (0.4, 0.0), (0.4, 0.5)),
                style=OverlayStyle(visible=False),
            )
        )
        high = surface.overlay_layer("high", z_order=100, owner_plugin_id="probe.high")
        high.add(Handle2D("handle-high", anchor_data, hit_radius_px=8.0))
        tool = RecordingTool("hit", action=EventAction.PASS_THROUGH)
        surface.set_active_tool(tool)

        # 最高 z_order 图层的 Handle 命中，同时回传 hit_overlay_id 与 hit_handle_id。
        surface.dispatch_pointer(make_press_2d("ov2", anchor_vp, phase="press"))
        event = tool.events[-1]
        self.assertEqual(event.hit_handle_id, "handle-high")
        self.assertEqual(event.hit_overlay_id, "handle-high")
        # 高图层另一个点：Handle 不命中（距 20px），低图层 Rect 覆盖 -> rect-low。
        surface.dispatch_pointer(make_press_2d("ov2", (anchor_vp[0] + 40.0, anchor_vp[1]), phase="press"))
        self.assertIsNone(tool.events[-1].hit_handle_id)
        self.assertEqual(tool.events[-1].hit_overlay_id, "rect-low")
        # 低图层点单独命中时 hit_overlay_id 为 point-low、hit_handle_id 为空。
        high.clear()
        surface.dispatch_pointer(make_press_2d("ov2", anchor_vp, phase="press"))
        self.assertEqual(tool.events[-1].hit_overlay_id, "point-low")
        self.assertIsNone(tool.events[-1].hit_handle_id)
        # 不可见多边形不参与命中（即使点在其内部）；Rect 在更低顺序 -> rect-low 命中。
        # 把点移到 Rect 之外的 y 下方与多边形可见同位置来验证 visible=False 跳过：
        low.clear()
        low.add(
            Polygon2D(
                "polygon-hidden",
                ((-1.0, -2.0), (1.0, -2.0), (0.0, 2.0)),
                style=OverlayStyle(visible=False),
            )
        )
        surface.dispatch_pointer(make_press_2d("ov2", anchor_vp, phase="press"))
        self.assertIsNone(tool.events[-1].hit_overlay_id)
        low.add(Polygon2D("polygon-shown", ((-1.0, -2.0), (1.0, -2.0), (0.0, 2.0))))
        surface.dispatch_pointer(make_press_2d("ov2", anchor_vp, phase="press"))
        self.assertEqual(tool.events[-1].hit_overlay_id, "polygon-shown")
        # 折线视口距离命中。
        low.clear()
        low.add(Polyline2D("line", ((float(xs[0]), float(ys[1])), (float(xs[1]), float(ys[1])))))
        mid = surface.map_data_to_viewport((float(xs[0]) + float(xs[1])) / 2.0, float(ys[1]))
        surface.dispatch_pointer(make_press_2d("ov2", (mid[0], mid[1] + 3.0), phase="press"))
        self.assertEqual(tool.events[-1].hit_overlay_id, "line")
        surface.dispatch_pointer(make_press_2d("ov2", (mid[0], mid[1] + 9.0), phase="press"))
        self.assertIsNone(tool.events[-1].hit_overlay_id)

    def test_tool_draft_cleared_on_esc_while_committed_overlay_survives(self):
        from bandscope.contracts.canvas import Polyline2D

        from bandscope.builtin.canvas.test_surfaces import OffscreenCanvas2DTestSurface

        surface = self.make_surface()
        surface.set_map(make_map_snapshot())
        committed = surface.overlay_layer("committed", owner_plugin_id="probe.committed")
        committed.add(Rect2D("kept", 0.0, 0.0, 1.0, 1.0))
        anchor_vp = surface.map_data_to_viewport(0.4, 0.0)

        class DraftTool(RecordingTool):
            def __init__(self, surface):
                super().__init__(
                    "draft-tool",
                    actions={
                        "press": EventAction.CONSUME,
                        "move": EventAction.CONSUME,
                        "release": EventAction.CONSUME,
                    },
                    owner_plugin_id="probe.tool",
                )
                self.surface = surface
                self.draft = None

            def on_activate(self, view_id):
                super().on_activate(view_id)
                self.draft = self.surface.overlay_layer("draft", owner_plugin_id="probe.tool")
                self.draft.add(Polyline2D("draft-line", ((0.0, 0.0), (0.2, 0.2))))

            def on_deactivate(self, view_id, reason="preempted"):
                super().on_deactivate(view_id, reason)
                if self.draft is not None:
                    self.draft.clear()

        tool = DraftTool(surface)
        surface.set_active_tool(tool)
        self.assertEqual(len(surface.overlays()), 2)
        self.assertEqual(len(surface.overlay_artists), 2)
        surface.dispatch_pointer(make_press_2d("ov2", anchor_vp, phase="press"))
        self.assertTrue(surface.camera_locked)
        surface.dispatch_pointer(make_press_2d("ov2", (anchor_vp[0] + 5, anchor_vp[1]), phase="move"))
        surface.cancel_active_tool("esc")
        self.assertIsNone(surface.active_tool)
        self.assertFalse(surface.camera_locked)
        self.assertEqual(tool.deactivated[-1], ("ov2", "esc"))
        self.assertEqual([e.phase for e in tool.events[-2:]], ["move", "cancel"])
        # 临时草稿已清，已提交持久叠加层保留。
        self.assertEqual([item.id for item in surface.overlays()], ["kept"])
        self.assertEqual(len(surface.overlay_artists), 1)


class Offscreen3DHitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def make_surface(self):
        from bandscope.builtin.canvas.test_surfaces import OffscreenCanvas3DTestSurface

        surface = OffscreenCanvas3DTestSurface(view_id="ov3")
        self.addCleanup(surface.close)
        snapshot = make_volume_snapshot(shape=(9, 7, 5))
        surface.set_volume(snapshot)
        xs, ys, es = (snapshot.axes[i].values for i in range(3))
        center_data = (float(xs[4]), float(ys[3]), float(es[2]))
        return surface, snapshot, center_data

    def dispatch_at(self, surface, tool, viewport_xy):
        ray = surface.pick_ray(viewport_xy)
        surface.dispatch_pointer(make_press_3d("ov3", viewport_xy, ray=ray, phase="press"))
        return tool.events[-1]

    def test_plane_fill_and_outline_have_distinct_hit_areas(self):
        surface, snapshot, center = self.make_surface()
        layer = surface.overlay_layer("cut", owner_plugin_id="probe.3d")
        tool = RecordingTool("plane", action=EventAction.PASS_THROUGH)
        surface.set_active_tool(tool)
        plane = Plane3D("section", center, (0., 0., 1.))
        layer.add(plane)
        middle = surface.map_data_to_display(center)
        self.assertIsNone(self.dispatch_at(surface, tool, middle).hit_overlay_id)
        edge = surface.map_data_to_display((snapshot.axes[0].values[0], center[1], center[2]))
        self.assertEqual(self.dispatch_at(surface, tool, edge).hit_overlay_id, "section")
        filled = OverlayStyle(fill=True, alpha=.35)
        layer.set_items([Plane3D("filled", center, (0., 0., 1.), style=filled)])
        hit = self.dispatch_at(surface, tool, middle)
        self.assertEqual(hit.hit_overlay_id, "filled")
        np.testing.assert_allclose(hit.hit_world_xyz, (0., 0., 0.), atol=1e-10)
        layer.set_items([
            Plane3D("outside", (0., 0., 50.), (0., 0., 1.), style=filled),
            Point3D("hidden", center, style=OverlayStyle(alpha=0.)),
            ParticleCloud3D("decorative", np.zeros((2, 3), dtype=np.float32)),
        ])
        self.assertIsNone(self.dispatch_at(surface, tool, middle).hit_overlay_id)

    def test_vtk_overlay_meshes_use_same_domain_and_clear_without_native_widget(self):
        import vtk
        from bandscope.builtin.canvas.surfaces import BuiltinSurface3D

        surface = BuiltinSurface3D(view_id="meshes")
        self.addCleanup(surface.dispose)
        self.assertFalse(surface.native_backend)
        snapshot = make_volume_snapshot(shape=(9, 7, 5))
        surface.set_render_model(snapshot)
        geometry = surface.geometry
        geometry.set_render_domain((0, 8, 0, 6, 0, 4), (1, 2, 3))
        center = geometry.map_world_to_data((0., 0., 0.))
        a = geometry.map_world_to_data((-.5, -.5, -.5))
        b = geometry.map_world_to_data((.5, .5, .5))
        renderer = vtk.vtkRenderer()
        window = vtk.vtkRenderWindow()
        window.AddRenderer(renderer)
        with patch.object(surface, "plotter", SimpleNamespace(renderer=renderer, ren_win=window)):
            surface._overlay_items = (
                Point3D("dot", center, style=OverlayStyle(alpha=.4)),
                Polyline3D("path", (a, center, b)),
                Plane3D("cut", center, (0., 0., 1.), style=OverlayStyle(fill=True)),
                Plane3D("edge", center, (1., 0., 0.)),
                Plane3D("out", (0., 0., 9.), (0., 0., 1.)),
                Handle3D("handle", center),
            )
            surface._sync_native_boxes()
            layer = surface._box_renderer
            props = surface._box_props
            self.assertEqual(layer.GetViewProps().GetNumberOfItems(), 5)
            dot = props[Point3D, "dot"]
            self.assertAlmostEqual(dot.GetProperty().GetOpacity(), .4)
            np.testing.assert_allclose(dot.GetMapper().GetInput().GetPoint(0), (4., 6., 6.))
            path = props[Polyline3D, "path"].GetMapper().GetInput()
            self.assertEqual(path.GetNumberOfLines(), 1)
            np.testing.assert_allclose(path.GetBounds(), (0., 8., 0., 12., 0., 12.))
            cut = props[Plane3D, "cut"].GetMapper().GetInput()
            self.assertEqual(cut.GetNumberOfPolys(), 2)
            np.testing.assert_allclose(cut.GetBounds(), (0., 8., 0., 12., 6., 6.))
            self.assertEqual(props[Plane3D, "edge"].GetMapper().GetInput().GetNumberOfLines(), 1)
            self.assertIn((Handle3D, "handle"), props)
            self.assertNotIn((Plane3D, "out"), props)
            surface._overlay_items = (Point3D("dot", a),)
            surface._sync_native_boxes()
            self.assertEqual(layer.GetViewProps().GetNumberOfItems(), 1)
            self.assertIs(surface._box_props[Point3D, "dot"], dot)
            np.testing.assert_allclose(dot.GetMapper().GetInput().GetPoint(0), (0., 0., 0.))
            surface._overlay_items = ()
            surface._sync_native_boxes()
            self.assertFalse(window.HasRenderer(layer))

    def test_handle_point_label_and_box_hit(self):
        surface, snapshot, center_data = self.make_surface()
        center_vp = surface.map_data_to_display(center_data)
        self.assertIsNotNone(center_vp)
        self.assertAlmostEqual(center_vp[0], 400.0, places=5)
        self.assertAlmostEqual(center_vp[1], 300.0, places=5)
        layer = surface.overlay_layer("layer", z_order=50, owner_plugin_id="probe.3d")
        layer.add(Handle3D("h3", center_data, radius_px=8.0))
        layer.add(Point3D("p3", center_data, hit_radius_px=4.0))
        layer.add(Label3D("label", center_data, "E0"))
        tool = RecordingTool("hit3d", action=EventAction.PASS_THROUGH)
        surface.set_active_tool(tool)

        event = self.dispatch_at(surface, tool, center_vp)
        # 同图层内可拾取手柄优先于点与文字标签；验证 hit_overlay_id 与世界坐标。
        self.assertEqual(event.hit_overlay_id, "h3")
        self.assertEqual(event.hit_handle_id, "h3")
        np.testing.assert_allclose(event.hit_world_xyz, (0.0, 0.0, 0.0), atol=1e-6)
        layer.remove("h3")
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertEqual(event.hit_overlay_id, "p3")
        self.assertIsNone(event.hit_handle_id)
        layer.remove("p3")
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertEqual(event.hit_overlay_id, "label")
        self.assertIsNone(event.hit_handle_id)
        # 半径外不命中。
        layer.clear()
        layer.add(Handle3D("h3", center_data, radius_px=6.0))
        far_vp = (center_vp[0] + 9.0, center_vp[1])
        event = self.dispatch_at(surface, tool, far_vp)
        self.assertIsNone(event.hit_handle_id)
        self.assertIsNone(event.hit_overlay_id)

        # Box3D：中心射线穿过盒子。
        layer.clear()
        xs, ys, es = (snapshot.axes[i].values for i in range(3))
        bounds = (
            (float(xs[3]), float(xs[5])),
            (float(ys[2]), float(ys[4])),
            (float(es[1]), float(es[3])),
        )
        layer.add(Box3D("box-1", bounds))
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertEqual(event.hit_overlay_id, "box-1")
        self.assertEqual(event.hit_handle_id, "box-1")
        self.assertIsNotNone(event.hit_world_xyz)
        # 射线未穿过盒子：左上角像素。
        event = self.dispatch_at(surface, tool, (2.0, 2.0))
        self.assertIsNone(event.hit_overlay_id)
        # selectable_faces=False 的盒子不参与面拾取。
        layer.clear()
        layer.add(Box3D("box-2", bounds, selectable_faces=False))
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertIsNone(event.hit_overlay_id)

        # Polyline3D 端点/线段像素命中。
        layer.clear()
        other_data = (float(xs[5]), float(ys[3]), float(es[2]))
        layer.add(Polyline3D("path", (center_data, other_data)))
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertEqual(event.hit_overlay_id, "path")

    def test_3d_handle_prefers_frontmost_and_supports_unbounded_picking(self):
        from bandscope.builtin.canvas.overlays import OverlayEngine
        from bandscope.builtin.canvas.surfaces import BuiltinSurface3D

        surface, snapshot, center_data = self.make_surface()
        xs, ys, es = (snapshot.axes[i].values for i in range(3))
        engine = OverlayEngine()
        layer = engine.acquire("ov3", "l1", z_order=60, owner_plugin_id="probe.3d")
        # 两个重叠手柄：后方手柄先注册，前方手柄后注册；点深度更小的前方手柄应胜出。
        back_data = (float(xs[4]), float(ys[4]), float(es[2]))
        front_data = (float(xs[4]), float(ys[1]), float(es[2]))
        back_vp = surface.geometry.map_data_to_display_unbounded(back_data)
        front_vp = surface.geometry.map_data_to_display_unbounded(front_data)
        self.assertIsNotNone(back_vp)
        self.assertIsNotNone(front_vp)
        # 构造共享同一屏幕位置的两个 Handle3D（分别传入不同深度）。
        layer.set_items(
            (
                Handle3D("h_back", back_data, radius_px=12.0),
                Handle3D("h_front", front_data, radius_px=12.0),
            )
        )
        depths = {back_data: 5.0, front_data: 2.0}
        hit_overlay, hit_handle, _world = engine.hit_test_3d(
            "ov3",
            front_vp,
            ray=surface.pick_ray(front_vp),
            data_to_world=surface.geometry.map_data_to_world_unbounded,
            world_to_display=surface.geometry.map_world_to_display,
            data_to_display=lambda _pt: front_vp,
            point_depth=lambda pt: depths.get(tuple(pt)),
        )
        self.assertEqual(hit_overlay, "h_front")
        self.assertEqual(hit_handle, "h_front")

        # 域外 Box3D 与 Handle3D 通过无界映射仍可命中。
        outside_x0, outside_x1 = float(xs[-1]) + 0.2, float(xs[-1]) + 0.6
        outside_center = ((outside_x0 + outside_x1) / 2.0, float(ys[3]), float(es[2]))
        outside_vp = surface.geometry.map_data_to_display_unbounded(outside_center)
        self.assertIsNotNone(outside_vp)
        layer.set_items(
            (
                Box3D(
                    "box_out",
                    ((outside_x0, outside_x1), (float(ys[2]), float(ys[4])), (float(es[1]), float(es[3]))),
                ),
                Handle3D("h_out", outside_center, radius_px=12.0),
            )
        )
        hit_overlay, hit_handle, hit_world = engine.hit_test_3d(
            "ov3",
            outside_vp,
            ray=surface.pick_ray(outside_vp),
            data_to_world=surface.geometry.map_data_to_world_unbounded,
            world_to_display=surface.geometry.map_world_to_display,
            data_to_display=surface.geometry.map_data_to_display_unbounded,
            point_depth=surface.geometry.data_depth_from_camera,
        )
        self.assertEqual(hit_overlay, "h_out")
        self.assertEqual(hit_handle, "h_out")
        self.assertIsNotNone(hit_world)

        # 3D 手柄球半径随所属交互盒对角线成比例缩放（对齐 1.x vtkBoxWidget）。
        dummy = BuiltinSurface3D.__new__(BuiltinSurface3D)
        handle_item = Handle3D("handle3d:r1:x1", (0.0, 0.0, 0.0), radius_px=12.0)
        big_diag = float(np.linalg.norm([100.0, 100.0, 100.0]))
        small_diag = float(np.linalg.norm([20.0, 20.0, 20.0]))
        big_r = dummy._handle_world_radius(
            handle_item,
            np.array([100.0, 50.0, 50.0]),
            [("r1", np.array([0.0, 0.0, 0.0]), np.array([100.0, 100.0, 100.0]), big_diag)],
        )
        small_r = dummy._handle_world_radius(
            handle_item,
            np.array([20.0, 10.0, 10.0]),
            [("r1", np.array([0.0, 0.0, 0.0]), np.array([20.0, 20.0, 20.0]), small_diag)],
        )
        self.assertAlmostEqual(big_r / small_r, 5.0, places=4)

    def test_3d_owner_isolation_and_clear(self):
        surface, _snapshot, center_data = self.make_surface()
        center_vp = surface.map_data_to_display(center_data)
        low = surface.overlay_layer("layer", owner_plugin_id="owner.a", z_order=10)
        high = surface.overlay_layer("layer", owner_plugin_id="owner.b", z_order=90)
        low.add(Handle3D("handle-a", center_data, radius_px=12.0))
        high.add(Handle3D("handle-b", center_data, radius_px=12.0))
        tool = RecordingTool("hit3d", action=EventAction.PASS_THROUGH)
        surface.set_active_tool(tool)
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertEqual(event.hit_handle_id, "handle-b")
        high.release()
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertEqual(event.hit_handle_id, "handle-a")
        low.clear()
        self.assertEqual(surface.overlays(), ())
        event = self.dispatch_at(surface, tool, center_vp)
        self.assertIsNone(event.hit_handle_id)


if __name__ == "__main__":
    unittest.main()
