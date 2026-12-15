# -*- coding: utf-8 -*-
"""2D/3D 统一输入路由、相机仲裁、强制取消时机与多视图隔离。"""
from __future__ import annotations

import unittest

import numpy as np

from bandscope.contracts.canvas import EventAction, Rect2D
from bandscope.contracts.services import CORE_CANVAS
from tests.support.plugin2_harness import HarnessKernel

from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    RecordingTool,
    ToolProvider,
    ensure_app,
    install_harness_extension_owners,
    make_map_snapshot,
    make_page,
    make_press_2d,
    make_press_3d,
    make_volume_snapshot,
)


class InputRoutingTests(unittest.TestCase):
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
        self.map_provider = FakePageProvider(
            "probe:map2d", surface_kind="2d", model_factory=lambda page: make_map_snapshot()
        )
        self.tool_a = RecordingTool(
            "tool-a",
            actions={
                "press": EventAction.CONSUME,
                "move": EventAction.CONSUME,
                "release": EventAction.CONSUME,
                "wheel": EventAction.CONSUME,
            },
            owner_plugin_id="probe.pages",
        )
        self.tool_b = RecordingTool("tool-b", action=EventAction.PASS_THROUGH)
        self.provider_a = ToolProvider(self.tool_a, owner_plugin_id="probe.pages")
        self.provider_b = ToolProvider(self.tool_b)
        self.plugin = self.kernel.activate(
            ContribPlugin(
                page_types=[self.map_provider],
                canvas_tools=[self.provider_a, self.provider_b],
            ),
            plugin_id="probe.pages",
        )
        self.page = make_page("p-map-1", "probe:map2d", "probe.pages")
        self.controller = self.canvas.attach_view("v-main", self.page, None)
        self.view_controller = self.canvas._views["v-main"].controller
        self.surface = self.view_controller.surface
        snapshot = make_map_snapshot()
        xs, ys = snapshot.axes[0].values, snapshot.axes[1].values
        self.data_point = (float(xs[2]), float(ys[2]))
        self.viewport = self.surface.map_data_to_viewport(*self.data_point)
        self.assertIsNotNone(self.viewport)

    def press(self, view_id, phase, viewport=None, **kwargs):
        return self.view_controller.dispatch_pointer(
            make_press_2d(
                view_id,
                viewport if viewport is not None else self.viewport,
                phase=phase,
                **kwargs,
            )
        )

    def test_activate_tool_lookup_preemption_and_deactivate(self):
        self.assertFalse(self.canvas.activate_tool("v-main", "tool-missing"))
        self.assertIsNone(self.canvas.active_tool("v-main"))
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        self.assertIs(self.canvas.active_tool("v-main"), self.tool_a)
        self.assertEqual(self.tool_a.activated, ["v-main"])
        router = self.canvas._views["v-main"].router
        self.assertEqual(router.exclusivity_group, "pointer_tool")
        # 同互斥组新工具抢占：旧工具收到 cancel 事件与 on_deactivate(preempted)。
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-b"))
        self.assertIs(self.canvas.active_tool("v-main"), self.tool_b)
        self.assertEqual(self.tool_a.deactivated, [("v-main", "preempted")])
        self.assertEqual(self.tool_a.events[-1].phase, "cancel")
        self.assertEqual(self.tool_b.activated, ["v-main"])
        # Esc 强制取消：cancel 指针事件后 on_deactivate(esc)，输入权归还。
        self.canvas.deactivate_tool("v-main", reason="esc")
        self.assertIsNone(self.canvas.active_tool("v-main"))
        self.assertEqual(self.tool_b.deactivated, [("v-main", "esc")])
        self.assertEqual(self.tool_b.events[-1].phase, "cancel")
        self.assertFalse(router.camera_locked)
        # 重复取消幂等。
        before = len(self.tool_b.deactivated)
        self.canvas.deactivate_tool("v-main", reason="esc")
        self.assertEqual(len(self.tool_b.deactivated), before)

    def test_consume_locks_gesture_and_pass_through_allows_camera(self):
        router = self.canvas._views["v-main"].router
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        action = self.press("v-main", "press")
        self.assertIs(action, EventAction.CONSUME)
        self.assertTrue(router.camera_locked)
        self.assertEqual(router.camera_events[-1][0], "blocked")
        # 锁定手势期间所有 move 直达工具，相机保持锁住。
        action = self.press("v-main", "move", button="none", viewport=(self.viewport[0] + 5, self.viewport[1]))
        self.assertIs(action, EventAction.CONSUME)
        self.assertTrue(router.camera_locked)
        self.assertEqual(router.camera_events[-1][0], "blocked")
        # release 交给工具后解锁。
        action = self.press("v-main", "release")
        self.assertIs(action, EventAction.CONSUME)
        self.assertFalse(router.camera_locked)
        self.assertEqual([e.phase for e in self.tool_a.events[-3:]], ["press", "move", "release"])
        # 非按下事件 CONSUME 只拦截当前事件，不锁定手势。
        self.press("v-main", "wheel", button="none", wheel_delta=1.5)
        self.assertFalse(router.camera_locked)
        self.assertEqual(router.camera_events[-1], ("blocked", "wheel", "none", "tool-a"))
        # PASS_THROUGH 工具：相机手势放行。
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-b"))
        router.camera_events.clear()
        action = self.press("v-main", "press")
        self.assertIs(action, EventAction.PASS_THROUGH)
        self.assertFalse(router.camera_locked)
        action = self.press("v-main", "move", button="none")
        self.assertIs(action, EventAction.PASS_THROUGH)
        self.assertFalse(router.camera_locked)
        self.assertEqual([e[0] for e in router.camera_events], ["allowed", "allowed"])
        self.assertEqual(len(self.tool_b.events), 2)

    def test_tool_exception_auto_cancels_and_returns_input(self):
        broken = RecordingTool(
            "broken", actions={"press": EventAction.CONSUME}, raise_on={"press"}, owner_plugin_id="probe.pages"
        )
        self.kernel.activate(
            ContribPlugin(canvas_tools=[ToolProvider(broken, owner_plugin_id="probe.pages")]),
            plugin_id="probe.tool.broken",
        )
        self.assertTrue(self.canvas.activate_tool("v-main", "broken"))
        router = self.canvas._views["v-main"].router
        action = self.press("v-main", "press")
        self.assertIs(action, EventAction.PASS_THROUGH)
        self.assertIsNone(self.canvas.active_tool("v-main"))
        self.assertFalse(router.camera_locked)
        self.assertEqual(broken.deactivated, [("v-main", "plugin_crashed")])
        self.assertTrue(self.canvas.health_check())

    def test_page_switch_cancels_tool_clears_overlays_and_disposes_old_controller(self):
        layer = self.canvas.acquire_overlay_layer(
            "v-main", "owned", owner_plugin_id="probe.pages"
        )
        layer.add(Rect2D("box", -1.0, -2.0, 0.0, 1.0))
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        self.press("v-main", "press")
        router = self.canvas._views["v-main"].router
        self.assertTrue(router.camera_locked)
        old_controller = self.controller
        old_view_controller = self.view_controller
        other_page = make_page("p-map-2", "probe:map2d", "probe.pages")
        new_controller = self.canvas.attach_view("v-main", other_page, None)
        self.assertIsNot(new_controller, old_controller)
        self.assertTrue(old_view_controller.disposed)
        self.assertEqual(self.tool_a.deactivated, [("v-main", "page_switched")])
        self.assertFalse(self.canvas._views["v-main"].router.camera_locked)
        # 旧页叠加层随切页清空；旧控制器已销毁。
        self.assertEqual(self.canvas._overlays.overlays("v-main"), ())
        self.assertTrue(layer.released)
        self.assertEqual(tuple(self.canvas.attached_views()), ("v-main",))

    def test_detach_view_cancels_tool_clears_only_its_overlays(self):
        page_other = make_page("p-map-other", "probe:map2d", "probe.pages")
        controller_other = self.canvas.attach_view("v-other", page_other, None)
        layer_main = self.canvas.acquire_overlay_layer("v-main", "l", owner_plugin_id="probe.a")
        layer_main.add(Rect2D("main", 0.0, 0.0, 1.0, 1.0))
        layer_other = self.canvas.acquire_overlay_layer("v-other", "l", owner_plugin_id="probe.a")
        layer_other.add(Rect2D("other", 0.0, 0.0, 1.0, 1.0))
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        self.press("v-main", "press")
        self.canvas.detach_view("v-main")
        self.assertEqual(self.tool_a.deactivated, [("v-main", "view_closed")])
        self.assertTrue(self.view_controller.disposed)
        self.assertTrue(layer_main.released)
        self.assertEqual(self.canvas._overlays.overlays("v-main"), ())
        self.assertEqual(tuple(self.canvas.attached_views()), ("v-other",))
        self.assertEqual([i.id for i in self.canvas._overlays.overlays("v-other")], ["other"])
        self.assertIsNotNone(controller_other.widget())
        self.assertFalse(self.canvas._views["v-other"].controller.disposed)
        self.assertIsNone(self.canvas.map_2d_viewport_to_data("v-main", 10.0, 10.0))

    def test_focus_loss_cancels_tool_but_keeps_committed_overlays(self):
        layer = self.canvas.acquire_overlay_layer("v-main", "l", owner_plugin_id="probe.a")
        layer.add(Rect2D("kept", 0.0, 0.0, 1.0, 1.0))
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        self.press("v-main", "press")
        self.canvas.set_view_focused("v-main", True)
        self.assertTrue(self.view_controller.focused)
        self.assertTrue(self.view_controller.host.is_focused())
        self.assertTrue(self.canvas._views["v-main"].router.camera_locked)
        self.canvas.set_view_focused("v-main", False)
        self.assertFalse(self.view_controller.focused)
        self.assertFalse(self.view_controller.host.is_focused())
        self.assertEqual(self.tool_a.deactivated, [("v-main", "view_unfocused")])
        self.assertFalse(self.canvas._views["v-main"].router.camera_locked)
        # 叠加层保留，视图仍挂载。
        self.assertEqual([i.id for i in self.canvas._overlays.overlays("v-main")], ["kept"])
        self.assertEqual(tuple(self.canvas.attached_views()), ("v-main",))

    def test_release_owner_cancels_tool_clears_overlays_and_detaches_page(self):
        layer = self.canvas.acquire_overlay_layer(
            "v-main", "l", owner_plugin_id="probe.pages"
        )
        layer.add(Rect2D("gone", 0.0, 0.0, 1.0, 1.0))
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        self.press("v-main", "press")
        summary = self.canvas.release_owner("probe.pages")
        self.assertEqual(summary["views_detached"], 1)
        self.assertEqual(summary["tools_cancelled"], 1)
        self.assertIn("v-main", summary["affected_views"])
        self.assertTrue(layer.released)
        self.assertTrue(self.view_controller.disposed)
        self.assertEqual(tuple(self.canvas.attached_views()), ())
        self.assertEqual(self.tool_a.deactivated, [("v-main", "plugin_unloaded")])
        self.assertTrue(self.canvas.health_check())

    def test_multi_view_surfaces_and_mappings_do_not_cross(self):
        snapshot_a = make_map_snapshot()
        snapshot_b = make_map_snapshot()

        def factory_a(page):
            return snapshot_a

        def factory_b(page):
            return snapshot_b

        provider_a = FakePageProvider("probe:map2d", surface_kind="2d", model_factory=factory_a)
        provider_b = FakePageProvider("probe:map2d", surface_kind="2d", model_factory=factory_b)
        # 用两个独立内核视图验证（替换页面提供者的模型无法按页切换，故直接比较对象隔离）。
        controller_b = self.canvas.attach_view(
            "v-b", make_page("p-b", "probe:map2d", "probe.pages"), None
        )
        view_b = self.canvas._views["v-b"].controller
        surface_b = view_b.surface
        self.assertIsNot(self.surface, surface_b)
        self.assertIsNot(self.surface.figure, surface_b.figure)
        self.assertIsNot(self.surface.canvas, surface_b.canvas)
        self.assertIsNot(self.surface._mapper, surface_b._mapper)
        # 叠加层按 view_id 隔离。
        layer_a = self.canvas.acquire_overlay_layer("v-main", "l", owner_plugin_id="probe.x")
        layer_a.add(Rect2D("only-a", 0.0, 0.0, 0.5, 0.5))
        layer_b = self.canvas.acquire_overlay_layer("v-b", "l", owner_plugin_id="probe.x")
        layer_b.add(Rect2D("only-b", 0.0, 0.0, 0.5, 0.5))
        self.assertEqual([i.id for i in self.canvas._overlays.overlays("v-main")], ["only-a"])
        self.assertEqual([i.id for i in self.canvas._overlays.overlays("v-b")], ["only-b"])
        self.assertEqual(
            [a.get_text() if hasattr(a, "get_text") else type(a).__name__ for a in self.surface.overlay_artists],
            [type(self.surface.overlay_artists[0]).__name__],
        )
        # 工具按 view 激活互不影响。
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        self.assertIsNone(self.canvas.active_tool("v-b"))
        self.press("v-main", "press")
        self.assertEqual(len(self.tool_a.events), 1)
        self.assertFalse(self.canvas._views["v-b"].router.camera_locked)
        # 焦点、切换与卸载互不影响。
        self.canvas.set_view_focused("v-b", True)
        self.assertTrue(view_b.host.is_focused())
        self.assertFalse(self.view_controller.host.is_focused())
        self.canvas.detach_view("v-main")
        self.assertEqual(tuple(self.canvas.attached_views()), ("v-b",))
        self.assertIsNotNone(controller_b.widget())
        self.assertFalse(view_b.disposed)
        self.assertEqual([i.id for i in self.canvas._overlays.overlays("v-b")], ["only-b"])
        self.assertIsNotNone(self.canvas.map_2d_data_to_viewport("v-b", 0.4, 0.0))
        self.assertIsNone(self.canvas.map_2d_data_to_viewport("v-main", 0.4, 0.0))
        # 服务级 2D 映射往返。
        vp = self.canvas.map_2d_data_to_viewport("v-b", 0.4, 0.0)
        back = self.canvas.map_2d_viewport_to_data("v-b", vp[0], vp[1])
        self.assertAlmostEqual(back[0], 0.4, places=6)
        self.assertAlmostEqual(back[1], 0.0, places=6)
        self.assertTrue(self.canvas.health_check())


    def test_real_qt_events_reach_active_tool_and_escape_cancels(self):
        from PyQt5.QtCore import QEvent, QPointF, Qt
        from PyQt5.QtGui import QKeyEvent, QMouseEvent

        # 2D 内置渲染面：鼠标事件转换成 PointerEvent2D。
        self.assertTrue(self.canvas.activate_tool("v-main", "tool-a"))
        widget = self.surface.widget()
        vp = self.surface.map_data_to_viewport(*self.data_point)
        press = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(vp[0], vp[1]),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.app.sendEvent(widget, press)
        event = self.tool_a.events[-1]
        self.assertEqual(event.phase, "press")
        self.assertEqual(event.button, "left")
        self.assertAlmostEqual(event.viewport_xy[0], vp[0], places=4)
        self.assertAlmostEqual(event.viewport_xy[1], vp[1], places=4)
        self.assertIsNotNone(event.data_xy)
        self.assertAlmostEqual(event.data_xy[0], self.data_point[0], places=5)
        self.assertAlmostEqual(event.data_xy[1], self.data_point[1], places=5)
        self.assertGreater(event.pixel_tolerance_data[0], 0.0)
        self.assertTrue(self.canvas._views["v-main"].router.camera_locked)
        move = QMouseEvent(
            QEvent.MouseMove,
            QPointF(vp[0] + 6.0, vp[1]),
            Qt.NoButton,
            Qt.LeftButton,
            Qt.ShiftModifier,
        )
        self.app.sendEvent(widget, move)
        event = self.tool_a.events[-1]
        self.assertEqual(event.phase, "move")
        self.assertEqual(event.button, "left")
        self.assertIn("shift", event.modifiers)
        release = QMouseEvent(
            QEvent.MouseButtonRelease,
            QPointF(vp[0] + 6.0, vp[1]),
            Qt.LeftButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        self.app.sendEvent(widget, release)
        self.assertEqual(self.tool_a.events[-1].phase, "release")
        self.assertFalse(self.canvas._views["v-main"].router.camera_locked)
        # Esc 取消活动工具。
        escape = QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        self.app.sendEvent(widget, escape)
        self.assertIsNone(self.canvas.active_tool("v-main"))
        self.assertEqual(self.tool_a.deactivated[-1], ("v-main", "esc"))
        self.assertEqual(self.tool_a.events[-1].phase, "cancel")

        # 3D 内置渲染面：鼠标事件转换成 PointerEvent3D（含射线与显示口径）。
        provider3d = FakePageProvider(
            "probe:volume3d", surface_kind="3d", model_factory=lambda page: make_volume_snapshot()
        )
        self.kernel.activate(
            ContribPlugin(page_types=[provider3d]), plugin_id="probe.volume"
        )
        controller3d = self.canvas.attach_view(
            "v3", make_page("p-3d", "probe:volume3d", "probe.volume"), None
        )
        self.assertIsNotNone(controller3d.widget())
        surface3d = self.canvas._views["v3"].controller.surface
        self.assertTrue(self.canvas.activate_tool("v3", "tool-a"))
        self.tool_a.events.clear()
        widget3d = surface3d.widget()
        press3d = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(400.0, 300.0),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.app.sendEvent(widget3d, press3d)
        event3d = self.tool_a.events[-1]
        self.assertEqual(event3d.phase, "press")
        self.assertEqual(event3d.viewport_xy, (400.0, 300.0))
        self.assertIsNotNone(event3d.ray.entry_world)
        self.assertEqual(event3d.display_scope, "static_3d")
        self.assertFalse(surface3d.camera_enabled)
        release3d = QMouseEvent(
            QEvent.MouseButtonRelease,
            QPointF(402.0, 300.0),
            Qt.LeftButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        self.app.sendEvent(widget3d, release3d)
        self.assertTrue(surface3d.camera_enabled)
        self.app.sendEvent(widget3d, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
        self.assertIsNone(self.canvas.active_tool("v3"))
        self.assertEqual(self.tool_a.deactivated[-1], ("v3", "esc"))

    def test_builtin_3d_surface_camera_arbitration(self):
        provider3d = FakePageProvider(
            "probe:volume3d", surface_kind="3d", model_factory=lambda page: make_volume_snapshot()
        )
        self.kernel.activate(
            ContribPlugin(
                page_types=[provider3d],
                canvas_tools=[ToolProvider(self.tool_a, owner_plugin_id="probe.volume")],
            ),
            plugin_id="probe.volume",
        )
        controller = self.canvas.attach_view(
            "v3", make_page("p-3d", "probe:volume3d", "probe.volume"), None
        )
        self.assertIsNotNone(controller.widget())
        view_3d = self.canvas._views["v3"].controller
        surface = view_3d.surface
        self.assertFalse(surface.native_backend)
        self.assertTrue(surface.camera_enabled)
        self.assertTrue(self.canvas.activate_tool("v3", "tool-a"))
        ray = self.canvas.pick_3d_ray("v3", 400.0, 300.0)
        action = view_3d.dispatch_pointer(
            make_press_3d("v3", (400.0, 300.0), ray=ray, phase="press")
        )
        self.assertIs(action, EventAction.CONSUME)
        self.assertFalse(surface.camera_enabled)
        view_3d.dispatch_pointer(
            make_press_3d("v3", (405.0, 300.0), ray=ray, phase="move", button="none")
        )
        self.assertFalse(surface.camera_enabled)
        view_3d.dispatch_pointer(
            make_press_3d("v3", (400.0, 300.0), ray=ray, phase="release")
        )
        self.assertTrue(surface.camera_enabled)
        # 放行工具：相机保持可用。
        self.assertTrue(self.canvas.activate_tool("v3", "tool-b"))
        self.assertTrue(surface.camera_enabled)
        action = view_3d.dispatch_pointer(
            make_press_3d("v3", (400.0, 300.0), ray=ray, phase="press")
        )
        self.assertIs(action, EventAction.PASS_THROUGH)
        self.assertTrue(surface.camera_enabled)


if __name__ == "__main__":
    unittest.main()
