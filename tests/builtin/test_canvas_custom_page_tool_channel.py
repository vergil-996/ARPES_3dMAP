# -*- coding: utf-8 -*-
"""自定义页通用工具通道：叠加层转发、指针路由、命中判定、Esc 与生命周期清理。"""
from __future__ import annotations

import unittest
from dataclasses import replace
from typing import Any, Dict, List, Optional, Tuple

from PyQt5.QtCore import QEvent, QPointF, Qt
from PyQt5.QtGui import QKeyEvent, QMouseEvent
from PyQt5.QtWidgets import QWidget

from bandscope.contracts.canvas import (
    EventAction,
    Handle2D,
    Line2D,
    OverlayStyle,
    Point2D,
    Polygon2D,
    Rect2D,
    Text2D,
)
from bandscope.contracts.services import CORE_CANVAS
from tests.support.plugin2_harness import HarnessKernel

from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    FakeViewController,
    MinimalViewController,
    RecordingTool,
    ToolProvider,
    ensure_app,
    install_harness_extension_owners,
    make_page,
    make_press_2d,
)


def _overlay_ids(items: Any) -> Tuple[str, ...]:
    return tuple(
        str(getattr(item, "id", None) or getattr(item, "hit_id", "")) for item in items
    )


class _ChannelController:
    """实现全部自定义页工具钩子的假控制器，坐标空间固定在视口矩形内。"""

    AXES_LEFT = 20.0
    AXES_TOP = 10.0
    AXES_WIDTH = 200.0
    AXES_HEIGHT = 100.0
    X_MIN, X_MAX = 0.0, 10.0
    Y_MIN, Y_MAX = 0.0, 5.0

    def __init__(self, view_id: str, page: Any, parent_widget: Any = None) -> None:
        self.view_id = str(view_id or "")
        self.page = page
        self._widget = QWidget(
            parent_widget if isinstance(parent_widget, QWidget) else None
        )
        self.overlay_items: Tuple[Any, ...] = ()
        self.overlay_events: List[Tuple[Any, ...]] = []
        self.sink_installs = 0
        self._dispatch: Any = None
        self._escape: Any = None
        self.last_action: Optional[EventAction] = None
        self.escape_results: List[bool] = []
        self.disposed = 0
        self.state: Dict[str, Any] = {"value": 1}

    # ---- 必选 PageViewController 方法 ----
    def widget(self) -> QWidget:
        return self._widget

    def export_view_state(self) -> Optional[Dict[str, Any]]:
        return dict(self.state)

    def restore_view_state(self, state: Any) -> None:
        self.state = dict(state or {})

    def dispose(self) -> None:
        self.disposed += 1
        self._dispatch = None
        self._escape = None

    # ---- 可选工具通道钩子 ----
    def set_overlay_items(self, items: Any) -> None:
        self.overlay_items = tuple(items or ())
        self.overlay_events.append(self.overlay_items)

    def map_viewport_to_data(self, vx: float, vy: float):
        if not (
            self.AXES_LEFT <= float(vx) <= self.AXES_LEFT + self.AXES_WIDTH
            and self.AXES_TOP <= float(vy) <= self.AXES_TOP + self.AXES_HEIGHT
        ):
            return None
        return self._viewport_to_data_unchecked(float(vx), float(vy))

    def map_viewport_to_data_unconstrained(self, vx: float, vy: float):
        return self._viewport_to_data_unchecked(float(vx), float(vy))

    def _viewport_to_data_unchecked(self, vx: float, vy: float):
        x = self.X_MIN + (vx - self.AXES_LEFT) / self.AXES_WIDTH * (self.X_MAX - self.X_MIN)
        y = self.Y_MAX - (vy - self.AXES_TOP) / self.AXES_HEIGHT * (self.Y_MAX - self.Y_MIN)
        return float(x), float(y)

    def map_data_to_viewport(self, x: float, y: float):
        vx = self.AXES_LEFT + (float(x) - self.X_MIN) / (self.X_MAX - self.X_MIN) * self.AXES_WIDTH
        vy = self.AXES_TOP + (self.Y_MAX - float(y)) / (self.Y_MAX - self.Y_MIN) * self.AXES_HEIGHT
        return float(vx), float(vy)

    def pixel_tolerance_data(self, vx: float, vy: float):
        return (
            0.5 / self.AXES_WIDTH * (self.X_MAX - self.X_MIN),
            0.5 / self.AXES_HEIGHT * (self.Y_MAX - self.Y_MIN),
        )

    def set_pointer_sink(self, dispatch: Any, escape: Any = None) -> None:
        self.sink_installs += 1
        self._dispatch = dispatch if callable(dispatch) else None
        self._escape = escape if callable(escape) else None

    # ---- 测试辅助 ----
    def send(
        self,
        phase: str,
        viewport_xy: Tuple[float, float],
        *,
        button: str = "left",
        modifiers: Any = frozenset(),
        wheel_delta: float = 0.0,
    ) -> EventAction:
        if not callable(self._dispatch):
            return EventAction.PASS_THROUGH
        action = self._dispatch(phase, button, modifiers, viewport_xy, wheel_delta)
        self.last_action = action
        return action

    def send_escape(self) -> bool:
        if not callable(self._escape):
            return False
        result = bool(self._escape())
        self.escape_results.append(result)
        return result


class _Popup:
    def __init__(self) -> None:
        self.visible = True

    def show(self) -> None:
        self.visible = True

    def hide(self) -> None:
        self.visible = False

    def isVisible(self) -> bool:
        return self.visible


class _PopupTool(RecordingTool):
    def __init__(self, tool_id: str = "popup-tool", **kwargs: Any) -> None:
        kwargs.setdefault("action", EventAction.PASS_THROUGH)
        super().__init__(tool_id, **kwargs)
        self.popup = _Popup()


class CustomPageToolChannelTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        from bandscope.builtin.canvas.entry import CanvasPlugin

        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)
        self.controllers: List[_ChannelController] = []
        self.tool_a = RecordingTool(
            "tool-a",
            actions={
                "press": EventAction.CONSUME,
                "move": EventAction.CONSUME,
                "release": EventAction.CONSUME,
            },
            owner_plugin_id="probe.channel",
        )
        self.tool_a.cursor_shape = "cross"
        self.tool_b = RecordingTool(
            "tool-b", action=EventAction.PASS_THROUGH, owner_plugin_id="probe.channel"
        )
        self.provider = FakePageProvider(
            "probe:channel",
            surface_kind="custom_widget",
            controller_factory=self._make_controller,
        )
        self.plugin = self.kernel.activate(
            ContribPlugin(
                page_types=[self.provider],
                canvas_tools=[
                    ToolProvider(self.tool_a, owner_plugin_id="probe.channel"),
                    ToolProvider(self.tool_b, owner_plugin_id="probe.channel"),
                ],
            ),
            plugin_id="probe.channel",
        )
        self.page = make_page("p-channel", "probe:channel", "probe.channel")
        self.projection = self.canvas.attach_view("v-channel", self.page, None)
        self.attached = self.canvas._views["v-channel"]
        self.controller = self.attached.controller.controller
        self.controller.overlay_events.clear()

    def _make_controller(self, view_id, page, parent_widget, ctx):
        controller = _ChannelController(view_id, page, parent_widget)
        self.controllers.append(controller)
        return controller

    def _acquire(self, layer_id: str, *, owner: str = "probe.tool", z_order: int = 50):
        return self.canvas.acquire_overlay_layer(
            "v-channel", layer_id, owner_plugin_id=owner, z_order=z_order
        )

    # ------------------------------------------------------------------ 叠加层
    def test_overlay_items_forwarded_with_z_order_and_cleared(self):
        low = self._acquire("low", owner="probe.low", z_order=10)
        high = self._acquire("high", owner="probe.high", z_order=80)
        self.assertEqual(self.controller.sink_installs, 1)

        high.add(Line2D("line-high", (1.0, 1.0), (9.0, 4.0)))
        self.assertEqual(_overlay_ids(self.controller.overlay_items), ("line-high",))
        low.add(Point2D("point-low", (2.0, 2.0)))
        # 按图层 z_order 升序聚合，低层在前。
        self.assertEqual(
            _overlay_ids(self.controller.overlay_items), ("point-low", "line-high")
        )
        high.add(Handle2D("handle-high", (5.0, 2.5)))
        self.assertEqual(
            _overlay_ids(self.controller.overlay_items),
            ("point-low", "line-high", "handle-high"),
        )
        high.set_items([Polygon2D("poly-high", ((1.0, 1.0), (2.0, 1.0), (1.5, 2.0)))])
        self.assertEqual(
            _overlay_ids(self.controller.overlay_items), ("point-low", "poly-high")
        )
        high.remove("poly-high")
        self.assertEqual(_overlay_ids(self.controller.overlay_items), ("point-low",))
        high.clear()
        self.assertEqual(_overlay_ids(self.controller.overlay_items), ("point-low",))
        low.release()
        self.assertEqual(self.controller.overlay_items, ())
        self.assertEqual(self.controller.overlay_events[-1], ())
        # 失败校验不破坏控制器已收到内容。
        bad = self._acquire("bad", owner="probe.bad")
        with self.assertRaises(Exception):
            bad.add(object())
        self.assertEqual(self.controller.overlay_items, ())

    # ------------------------------------------------------------------ 指针映射与路由
    def test_pointer_mapping_routing_action_and_cursor(self):
        self.assertTrue(self.canvas.activate_tool("v-channel", "tool-a"))
        self.assertEqual(
            self.controller.widget().cursor().shape(), Qt.CrossCursor
        )
        vp = self.controller.map_data_to_viewport(5.0, 2.5)
        self.assertEqual(vp, (120.0, 60.0))
        # 服务级映射与控制器钩子互通。
        self.assertEqual(self.canvas.map_2d_viewport_to_data("v-channel", 120.0, 60.0), (5.0, 2.5))
        self.assertEqual(self.canvas.map_2d_data_to_viewport("v-channel", 5.0, 2.5), (120.0, 60.0))
        self.assertEqual(self.canvas.map_2d_viewport_to_data("v-channel", 0.0, 0.0), None)

        action = self.controller.send(
            "press", vp, button="left", modifiers=frozenset({"shift"})
        )
        self.assertIs(action, EventAction.CONSUME)
        self.assertIs(self.controller.last_action, EventAction.CONSUME)
        event = self.tool_a.events[-1]
        self.assertEqual(event.view_id, "v-channel")
        self.assertEqual(event.page_id, "p-channel")
        self.assertEqual(event.phase, "press")
        self.assertEqual(event.button, "left")
        self.assertEqual(event.modifiers, frozenset({"shift"}))
        self.assertAlmostEqual(event.viewport_xy[0], 120.0, places=6)
        self.assertAlmostEqual(event.viewport_xy[1], 60.0, places=6)
        self.assertAlmostEqual(event.data_xy[0], 5.0, places=6)
        self.assertAlmostEqual(event.data_xy[1], 2.5, places=6)
        self.assertTrue(event.in_axes)
        self.assertAlmostEqual(event.pixel_tolerance_data[0], 0.025, places=6)
        self.assertAlmostEqual(event.pixel_tolerance_data[1], 0.025, places=6)
        self.assertTrue(self.attached.router.camera_locked)

        action = self.controller.send("move", (130.0, 70.0), button="left")
        self.assertIs(action, EventAction.CONSUME)
        self.assertEqual(self.tool_a.events[-1].phase, "move")
        action = self.controller.send("release", (130.0, 70.0), button="left")
        self.assertIs(action, EventAction.CONSUME)
        self.assertFalse(self.attached.router.camera_locked)

        # 轴外视口：data_xy 为 None 且 in_axes False。
        action = self.controller.send("press", (300.0, 200.0))
        self.assertIs(action, EventAction.CONSUME)
        outside = self.tool_a.events[-1]
        self.assertIsNone(outside.data_xy)
        self.assertFalse(outside.in_axes)
        self.controller.send("release", (300.0, 200.0))

        # 退出工具后恢复本服务设置过的光标。
        self.canvas.deactivate_tool("v-channel", reason="esc")
        self.assertNotEqual(self.controller.widget().cursor().shape(), Qt.CrossCursor)

    def test_no_tool_skips_dispatch_and_hook_errors_are_contained(self):
        # 无活动工具：不派发，不做映射与命中判定。
        router = self.attached.router
        camera_before = len(getattr(router, "camera_events", ()))
        action = self.controller.send("move", (120.0, 60.0), button="none")
        self.assertIs(action, EventAction.PASS_THROUGH)
        self.assertEqual(len(getattr(router, "camera_events", ())), camera_before)
        self.assertEqual(self.tool_a.events, [])

        # 控制器钩子抛错：异常不冒泡，工具收到未映射的事件。
        self.assertTrue(self.canvas.activate_tool("v-channel", "tool-a"))

        def _boom(vx, vy):
            raise RuntimeError("boom")

        original = self.controller.map_viewport_to_data
        self.controller.map_viewport_to_data = _boom
        try:
            action = self.controller.send("press", (120.0, 60.0), button="left")
        finally:
            self.controller.map_viewport_to_data = original
        self.assertIs(action, EventAction.CONSUME)
        event = self.tool_a.events[-1]
        self.assertEqual(event.phase, "press")
        self.assertIsNone(event.data_xy)
        self.assertFalse(event.in_axes)
        self.controller.send("release", (120.0, 60.0), button="left")

    # ------------------------------------------------------------------ 命中判定
    def test_overlay_and_handle_hit_testing_matches_builtin_semantics(self):
        self.assertTrue(self.canvas.activate_tool("v-channel", "tool-a"))
        low = self._acquire("low", owner="probe.low", z_order=10)
        high = self._acquire("high", owner="probe.high", z_order=100)
        anchor_data = (5.0, 2.5)
        anchor_vp = self.controller.map_data_to_viewport(*anchor_data)
        low.set_items(
            [
                Rect2D("rect-low", 0.0, 0.0, 10.0, 5.0),
                Point2D("point-low", anchor_data, hit_radius_px=6.0),
            ]
        )
        high.add(Handle2D("handle-high", anchor_data, hit_radius_px=8.0))

        # 最高 z_order 图层的 Handle 命中，同时回填 hit_overlay_id 与 hit_handle_id。
        self.controller.send("press", anchor_vp)
        event = self.tool_a.events[-1]
        self.assertEqual(event.hit_handle_id, "handle-high")
        self.assertEqual(event.hit_overlay_id, "handle-high")
        # 偏离手柄 40px：Handle 不命中，低层 Rect 命中。
        self.controller.send("press", (anchor_vp[0] + 40.0, anchor_vp[1]))
        event = self.tool_a.events[-1]
        self.assertIsNone(event.hit_handle_id)
        self.assertEqual(event.hit_overlay_id, "rect-low")
        # 清除高层后：低层 Point 优先于 Rect，命中 point-low。
        high.clear()
        self.controller.send("press", anchor_vp)
        event = self.tool_a.events[-1]
        self.assertEqual(event.hit_overlay_id, "point-low")
        self.assertIsNone(event.hit_handle_id)
        # 不可见多边形不参与命中；可见多边形按数据坐标点内判定命中。
        low.clear()
        low.add(
            Polygon2D(
                "polygon-hidden",
                ((4.0, 1.0), (6.0, 1.0), (6.0, 4.0), (4.0, 4.0)),
                style=OverlayStyle(visible=False),
            )
        )
        self.controller.send("press", anchor_vp)
        event = self.tool_a.events[-1]
        self.assertIsNone(event.hit_overlay_id)
        self.assertIsNone(event.hit_handle_id)
        low.add(
            Polygon2D(
                "polygon-shown",
                ((4.0, 1.0), (6.0, 1.0), (6.0, 4.0), (4.0, 4.0)),
            )
        )
        self.controller.send("press", anchor_vp)
        self.assertEqual(self.tool_a.events[-1].hit_overlay_id, "polygon-shown")
        # Line2D 按视口距离 4px 阈值命中。
        low.clear()
        low.add(Line2D("line", (5.0, 2.5), (9.0, 2.5)))
        self.controller.send("press", anchor_vp)
        self.assertEqual(self.tool_a.events[-1].hit_overlay_id, "line")
        self.controller.send("press", (anchor_vp[0], anchor_vp[1] + 3.0))
        self.assertEqual(self.tool_a.events[-1].hit_overlay_id, "line")
        self.controller.send("press", (anchor_vp[0], anchor_vp[1] + 6.0))
        self.assertIsNone(self.tool_a.events[-1].hit_overlay_id)

    # ------------------------------------------------------------------ Esc 两级退出
    def test_escape_two_level_exit_via_controller_sink(self):
        popup_tool = _PopupTool("popup-tool", owner_plugin_id="probe.channel")
        self.kernel.activate(
            ContribPlugin(canvas_tools=[ToolProvider(popup_tool, owner_plugin_id="probe.channel")]),
            plugin_id="probe.channel.popup",
        )
        self.assertTrue(self.canvas.activate_tool("v-channel", "popup-tool"))
        popup_tool.popup.show()
        self.assertTrue(popup_tool.popup.isVisible())
        # 第一次 Esc：关闭工具浮窗，工具保持活动。
        self.assertTrue(self.controller.send_escape())
        self.assertFalse(popup_tool.popup.isVisible())
        self.assertIs(self.canvas.active_tool("v-channel"), popup_tool)
        # 第二次 Esc：停用工具并派发 cancel。
        self.assertTrue(self.controller.send_escape())
        self.assertIsNone(self.canvas.active_tool("v-channel"))
        self.assertEqual(popup_tool.deactivated[-1], ("v-channel", "esc"))
        self.assertEqual(popup_tool.events[-1].phase, "cancel")
        # 无活动工具：不消费。
        self.assertFalse(self.controller.send_escape())
        self.assertEqual(len(popup_tool.deactivated), 1)

    # ------------------------------------------------------------------ 工具互斥
    def test_tool_exclusivity_preemption_on_custom_page(self):
        self.assertTrue(self.canvas.activate_tool("v-channel", "tool-a"))
        vp = self.controller.map_data_to_viewport(5.0, 2.5)
        self.assertIs(self.controller.send("press", vp), EventAction.CONSUME)
        self.assertTrue(self.attached.router.camera_locked)
        # 同互斥组新工具抢占：旧工具收到 cancel 与 on_deactivate(preempted)。
        self.assertTrue(self.canvas.activate_tool("v-channel", "tool-b"))
        self.assertIs(self.canvas.active_tool("v-channel"), self.tool_b)
        self.assertEqual(self.tool_a.deactivated[-1], ("v-channel", "preempted"))
        self.assertEqual(self.tool_a.events[-1].phase, "cancel")
        self.assertFalse(self.attached.router.camera_locked)
        # 新工具返回 PASS_THROUGH 时事件回传给控制器且不锁相机。
        action = self.controller.send("press", vp)
        self.assertIs(action, EventAction.PASS_THROUGH)
        self.assertIs(self.controller.last_action, EventAction.PASS_THROUGH)
        self.assertEqual(self.tool_b.events[-1].phase, "press")
        self.assertFalse(self.attached.router.camera_locked)
        # 切到高优先级工具同样抢占，旧工具收到 preempted。
        self.assertTrue(self.canvas.activate_tool("v-channel", "tool-a"))
        self.assertEqual(self.tool_b.deactivated[-1], ("v-channel", "preempted"))

    # ------------------------------------------------------------------ 生命周期清理
    def test_view_close_and_plugin_unload_remove_overlays(self):
        layer = self._acquire("calib", owner="probe.tool", z_order=70)
        layer.add(Line2D("line", (1.0, 1.0), (9.0, 4.0)))
        self.assertEqual(_overlay_ids(self.controller.overlay_items), ("line",))
        self.assertTrue(self.canvas.activate_tool("v-channel", "tool-a"))
        self.controller.send("press", (120.0, 60.0))
        self.assertTrue(self.attached.router.camera_locked)
        stale_dispatch = self.controller._dispatch
        self.canvas.detach_view("v-channel")
        self.assertIs(
            stale_dispatch("press", "left", frozenset(), (120.0, 60.0), 0.0),
            EventAction.PASS_THROUGH,
        )
        self.assertTrue(layer.released)
        self.assertEqual(self.canvas._overlays.overlays("v-channel"), ())
        self.assertEqual(self.controller.disposed, 1)
        self.assertEqual(self.tool_a.deactivated[-1], ("v-channel", "view_closed"))
        self.assertEqual(tuple(self.canvas.attached_views()), ())
        # 摘除后的陈旧回调安全返回 PASS_THROUGH。
        self.assertIs(self.controller.send("press", (120.0, 60.0)), EventAction.PASS_THROUGH)

        # 重新挂载后：工具插件停用但保留视图时，叠加层被摘除且控制器收到空序列。
        page2 = make_page("p-channel-2", "probe:channel", "probe.channel")
        self.canvas.attach_view("v-keep", page2, None)
        controller2 = self.canvas._views["v-keep"].controller.controller
        controller2.overlay_events.clear()
        layer2 = self.canvas.acquire_overlay_layer(
            "v-keep", "calib", owner_plugin_id="probe.tool"
        )
        layer2.add(Point2D("p", (3.0, 3.0)))
        self.assertEqual(_overlay_ids(controller2.overlay_items), ("p",))
        summary = self.canvas.release_owner("probe.tool", preserve_views=True)
        self.assertIn("v-keep", summary["affected_views"])
        self.assertEqual(summary["views_detached"], 0)
        self.assertTrue(layer2.released)
        self.assertEqual(self.canvas._overlays.overlays("v-keep"), ())
        self.assertEqual(controller2.overlay_items, ())
        self.assertEqual(controller2.overlay_events[-1], ())
        self.assertIn("v-keep", self.canvas.attached_views())

        # 页面插件停用：视图卸载、控制器 dispose、叠加层释放。
        layer3 = self.canvas.acquire_overlay_layer(
            "v-keep", "owned", owner_plugin_id="probe.channel"
        )
        layer3.add(Text2D("txt", (1.0, 1.0), "owned"))
        summary2 = self.canvas.release_owner("probe.channel")
        self.assertEqual(summary2["views_detached"], 1)
        self.assertTrue(layer3.released)
        self.assertEqual(controller2.disposed, 1)
        self.assertEqual(tuple(self.canvas.attached_views()), ())
        self.assertEqual(self.canvas._overlays.overlays("v-keep"), ())

    # ------------------------------------------------------------------ 未实现钩子行为不变
    def test_controller_without_hooks_keeps_existing_behavior(self):
        minimal_provider = FakePageProvider(
            "probe:minimal",
            surface_kind="custom_widget",
            controller_factory=lambda view_id, page, parent, ctx: MinimalViewController(
                view_id, page, parent
            ),
        )
        self.kernel.activate(
            ContribPlugin(page_types=[minimal_provider]), plugin_id="probe.minimal"
        )
        page = make_page("p-min", "probe:minimal", "probe.minimal")
        projection = self.canvas.attach_view("v-min", page, None)
        attached_min = self.canvas._views["v-min"]
        minimal = attached_min.controller.controller
        self.assertIsInstance(minimal, MinimalViewController)
        self.assertIsNone(attached_min.surface)
        self.assertEqual(attached_min.router.surface_kind, "custom_widget")
        for name in ("set_overlay_items", "map_viewport_to_data", "set_pointer_sink"):
            self.assertFalse(hasattr(minimal, name))

        # 叠加层仍登记在引擎，但不转发给未实现钩子的控制器。
        layer = self.canvas.acquire_overlay_layer(
            "v-min", "layer", owner_plugin_id="probe.tool"
        )
        layer.add(Handle2D("h-min", (0.0, 0.0), hit_radius_px=100.0))
        self.assertEqual(len(self.canvas._overlays.overlays("v-min")), 1)
        self.assertFalse(hasattr(minimal, "overlay_items"))

        # 服务级坐标映射返回 None，与改造前一致。
        self.assertIsNone(self.canvas.map_2d_viewport_to_data("v-min", 0.0, 0.0))
        self.assertIsNone(self.canvas.map_2d_data_to_viewport("v-min", 0.0, 0.0))

        # 直接派发的指针事件不做数据映射/命中判定，仍按原路径路由给工具。
        self.assertTrue(self.canvas.activate_tool("v-min", "tool-a"))
        # 未实现钩子的控制器：工具光标不得改动该页控件。
        self.assertEqual(minimal.widget().cursor().shape(), Qt.ArrowCursor)
        event = make_press_2d("v-min", (0.0, 0.0), phase="press")
        action = attached_min.controller.dispatch_pointer(event)
        self.assertIs(action, EventAction.CONSUME)
        seen = self.tool_a.events[-1]
        self.assertEqual(seen.view_id, "v-min")
        self.assertEqual(seen.page_id, "p-min")
        self.assertIsNone(seen.data_xy)
        self.assertFalse(seen.in_axes)
        self.assertIsNone(seen.hit_overlay_id)
        self.assertIsNone(seen.hit_handle_id)
        self.assertEqual(seen.pixel_tolerance_data, event.pixel_tolerance_data)
        attached_min.controller.dispatch_pointer(
            make_press_2d("v-min", (0.0, 0.0), phase="release")
        )
        self.assertFalse(attached_min.router.camera_locked)

        # 旧可选钩子（主题/焦点/更新）在普通控制器上仍正常转发。
        fake_provider = FakePageProvider(
            "probe:fake",
            surface_kind="custom_widget",
            controller_factory=lambda view_id, page, parent, ctx: FakeViewController(
                view_id, page, parent, label="legacy"
            ),
        )
        self.kernel.activate(
            ContribPlugin(page_types=[fake_provider]), plugin_id="probe.fake"
        )
        fake_page = make_page("p-fake", "probe:fake", "probe.fake")
        self.canvas.attach_view("v-fake", fake_page, None)
        fake = self.canvas._views["v-fake"].controller.controller
        self.canvas.set_view_focused("v-fake", True)
        self.canvas.set_view_focused("v-fake", False)
        self.assertEqual(fake.focus_events, [True, False])
        updated = replace(fake_page, title="renamed")
        self.assertEqual(self.canvas.notify_page_updated(updated), 1)
        self.assertEqual(fake.page_updates[-1], updated)
        fake.theme_events.clear()
        self.canvas.set_theme("dark")
        self.assertEqual(fake.theme_events, ["dark"])

        # 关闭仍正常 dispose。
        self.canvas.detach_view("v-min")
        self.assertEqual(minimal.disposed, 1)
        self.assertIsNotNone(projection.widget())


class CurvesViewControllerChannelTests(unittest.TestCase):
    """真实 CurvesViewController 通过画布服务接收叠加层、Qt 指针事件与 Esc。"""

    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        from bandscope.builtin.spectral_analysis.providers import CurvesViewController

        self.CurvesViewController = CurvesViewController
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        from bandscope.builtin.canvas.entry import CanvasPlugin

        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.addCleanup(self.kernel.shutdown)
        self.context = {
            "view": "curves",
            "curves": [
                {"x_data": [0.0, 1.0, 2.0, 3.0], "y_data": [0.0, 2.0, 1.0, 3.0], "label": "A"},
                {"x_data": [0.0, 1.0, 2.0, 3.0], "y_data": [0.5, 1.0, 1.5, 2.0], "label": "B"},
            ],
            "title": "Curves",
            "xlabel": "E (eV)",
            "ylabel": "Intensity",
            "x_axis_key": "E",
        }
        self.created: List[Any] = []
        controller_cls = CurvesViewController
        context = self.context

        def context_builder(page, data, cancel):
            return context

        def factory(view_id, page, parent_widget, ctx):
            controller = controller_cls(view_id, page, parent_widget, ctx, context_builder)
            self.created.append(controller)
            return controller

        self.provider = FakePageProvider(
            "probe:curves", surface_kind="custom_widget", controller_factory=factory
        )
        self.tool = RecordingTool(
            "calib-tool",
            actions={
                "press": EventAction.CONSUME,
                "move": EventAction.CONSUME,
                "release": EventAction.CONSUME,
            },
            owner_plugin_id="probe.calib",
        )
        self.kernel.activate(
            ContribPlugin(
                page_types=[self.provider],
                canvas_tools=[ToolProvider(self.tool, owner_plugin_id="probe.calib")],
            ),
            plugin_id="probe.calib",
        )
        self.page = make_page("p-curves", "probe:curves", "probe.calib")
        self.projection = self.canvas.attach_view("v-curves", self.page, None)
        self.view = self.canvas._views["v-curves"]
        self.controller = self.view.controller.controller
        self.assertIsInstance(self.controller, CurvesViewController)

    def test_real_controller_overlay_drawing_and_clear(self):
        from matplotlib.lines import Line2D as MplLine2D
        from matplotlib.patches import Polygon as MplPolygon
        from matplotlib.text import Text as MplText

        self.assertGreaterEqual(len(self.controller._axes.lines), 2)
        layer = self.canvas.acquire_overlay_layer(
            "v-curves", "calib", owner_plugin_id="probe.calib", z_order=70
        )
        layer.set_items(
            [
                Line2D(
                    "fit",
                    (0.5, 0.5),
                    (2.5, 2.5),
                    style=OverlayStyle(color="#ff0000", line_width=2.0),
                ),
                Handle2D(
                    "h",
                    (1.5, 1.5),
                    hit_radius_px=9.0,
                    style=OverlayStyle(color="#00ff00", square_handle=False),
                ),
                Polygon2D(
                    "region",
                    ((0.2, 0.2), (1.0, 0.2), (0.6, 1.0)),
                    style=OverlayStyle(color="#0000ff", fill=True, alpha=0.4),
                ),
                Text2D("label", (0.8, 2.0), "peak"),
                Line2D("hidden", (0.0, 0.0), (1.0, 1.0), style=OverlayStyle(visible=False)),
            ]
        )
        artists = self.controller.overlay_artists
        self.assertEqual(len(artists), 4)
        self.assertIsInstance(artists[0], MplLine2D)
        self.assertAlmostEqual(artists[0].get_color()[0], 1.0)
        self.assertIsInstance(artists[1], MplLine2D)
        self.assertEqual(artists[1].get_marker(), "o")
        self.assertAlmostEqual(artists[1].get_markersize(), max(5.0, 9.0 * 0.6))
        self.assertIsInstance(artists[2], MplPolygon)
        self.assertIsInstance(artists[3], MplText)
        self.assertEqual(artists[3].get_text(), "peak")
        self.assertIn(artists[3], self.controller._axes.texts)
        self.assertIn(artists[2], self.controller._axes.patches)
        # 清空叠加层会同步移除 artist。
        layer.clear()
        self.assertEqual(self.controller.overlay_artists, ())
        self.assertEqual(list(self.controller._axes.patches), [])
        self.assertNotIn(artists[3], self.controller._axes.texts)
        # 重新设置后在页面更新重绘中保留。
        layer.add(Point2D("p", (1.0, 1.0)))
        self.assertEqual(len(self.controller.overlay_artists), 1)
        self.controller.on_page_updated(self.page)
        self.assertEqual(len(self.controller.overlay_artists), 1)
        layer.release()
        self.assertEqual(self.controller.overlay_artists, ())

    def test_real_controller_mapping_and_qt_pointer_forwarding(self):
        from matplotlib.patches import Polygon as MplPolygon

        point = (1.5, 1.5)
        vp = self.controller.map_data_to_viewport(*point)
        self.assertIsNotNone(vp)
        back = self.controller.map_viewport_to_data(*vp)
        self.assertIsNotNone(back)
        self.assertAlmostEqual(back[0], point[0], places=6)
        self.assertAlmostEqual(back[1], point[1], places=6)
        tol = self.controller.pixel_tolerance_data(*vp)
        self.assertGreater(tol[0], 0.0)
        self.assertGreater(tol[1], 0.0)
        self.assertIsNone(self.controller.map_viewport_to_data(-50.0, -50.0))
        self.assertIsNotNone(self.controller.map_viewport_to_data_unconstrained(-50.0, -50.0))
        # 服务级映射对自定义页可用。
        self.assertEqual(self.canvas.map_2d_data_to_viewport("v-curves", *point), vp)
        service_back = self.canvas.map_2d_viewport_to_data("v-curves", *vp)
        self.assertAlmostEqual(service_back[0], point[0], places=6)
        self.assertAlmostEqual(service_back[1], point[1], places=6)

        self.assertTrue(self.canvas.activate_tool("v-curves", "calib-tool"))
        layer = self.canvas.acquire_overlay_layer(
            "v-curves", "calib", owner_plugin_id="probe.calib", z_order=80
        )
        layer.set_items(
            [
                Line2D("fit", (0.5, 0.5), (2.5, 2.5)),
                Handle2D("h", point, hit_radius_px=9.0),
                Polygon2D("region", ((0.2, 0.2), (1.0, 0.2), (0.6, 1.0))),
                Text2D("label", (0.8, 2.0), "peak"),
            ]
        )
        self.assertIsInstance(self.controller.overlay_artists[2], MplPolygon)
        widget = self.controller._canvas

        press = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(vp[0], vp[1]),
            Qt.LeftButton,
            Qt.LeftButton,
            Qt.NoModifier,
        )
        self.assertTrue(self.controller._filter_qt_event(widget, press))
        event = self.tool.events[-1]
        self.assertEqual(event.phase, "press")
        self.assertEqual(event.button, "left")
        self.assertEqual(event.page_id, "p-curves")
        self.assertAlmostEqual(event.viewport_xy[0], vp[0], places=6)
        self.assertAlmostEqual(event.viewport_xy[1], vp[1], places=6)
        self.assertAlmostEqual(event.data_xy[0], point[0], places=5)
        self.assertAlmostEqual(event.data_xy[1], point[1], places=5)
        self.assertTrue(event.in_axes)
        self.assertGreater(event.pixel_tolerance_data[0], 0.0)
        self.assertEqual(event.hit_handle_id, "h")
        self.assertEqual(event.hit_overlay_id, "h")
        self.assertTrue(self.view.router.camera_locked)

        moved_vp = (vp[0] + 10.0, vp[1] + 5.0)
        move = QMouseEvent(
            QEvent.MouseMove,
            QPointF(moved_vp[0], moved_vp[1]),
            Qt.NoButton,
            Qt.LeftButton,
            Qt.ShiftModifier,
        )
        self.app.sendEvent(widget, move)
        event = self.tool.events[-1]
        self.assertEqual(event.phase, "move")
        self.assertEqual(event.button, "left")
        self.assertIn("shift", event.modifiers)
        expected_data = self.controller.map_viewport_to_data(*moved_vp)
        self.assertAlmostEqual(event.data_xy[0], expected_data[0], places=5)
        self.assertAlmostEqual(event.data_xy[1], expected_data[1], places=5)

        release = QMouseEvent(
            QEvent.MouseButtonRelease,
            QPointF(moved_vp[0], moved_vp[1]),
            Qt.LeftButton,
            Qt.NoButton,
            Qt.NoModifier,
        )
        self.app.sendEvent(widget, release)
        self.assertEqual(self.tool.events[-1].phase, "release")
        self.assertFalse(self.view.router.camera_locked)

    def test_real_controller_right_button_press_is_not_forwarded(self):
        self.assertTrue(self.canvas.activate_tool("v-curves", "calib-tool"))
        widget = self.controller._canvas
        vp = self.controller.map_data_to_viewport(1.5, 1.5)
        before = len(self.tool.events)
        right_press = QMouseEvent(
            QEvent.MouseButtonPress,
            QPointF(vp[0], vp[1]),
            Qt.RightButton,
            Qt.RightButton,
            Qt.NoModifier,
        )
        self.assertFalse(self.controller._filter_qt_event(widget, right_press))
        self.assertEqual(len(self.tool.events), before)

    def test_real_controller_escape_two_level_and_view_close_cleanup(self):
        popup_tool = _PopupTool("curve-popup", owner_plugin_id="probe.calib")
        self.kernel.activate(
            ContribPlugin(canvas_tools=[ToolProvider(popup_tool, owner_plugin_id="probe.calib")]),
            plugin_id="probe.calib.popup",
        )
        self.assertTrue(self.canvas.activate_tool("v-curves", "curve-popup"))
        popup_tool.popup.show()
        widget = self.controller._canvas
        self.app.sendEvent(
            widget, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        )
        self.assertFalse(popup_tool.popup.isVisible())
        self.assertIs(self.canvas.active_tool("v-curves"), popup_tool)
        self.app.sendEvent(
            widget, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
        )
        self.assertIsNone(self.canvas.active_tool("v-curves"))
        self.assertEqual(popup_tool.deactivated[-1], ("v-curves", "esc"))
        self.assertEqual(popup_tool.events[-1].phase, "cancel")
        self.assertFalse(
            self.controller._filter_qt_event(
                widget, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier)
            )
        )

        layer = self.canvas.acquire_overlay_layer(
            "v-curves", "calib", owner_plugin_id="probe.calib"
        )
        layer.set_items([Line2D("fit", (0.5, 0.5), (2.5, 2.5)), Text2D("lbl", (1.0, 1.0), "x")])
        self.assertEqual(len(self.controller.overlay_artists), 2)
        self.canvas.detach_view("v-curves")
        self.assertTrue(layer.released)
        self.assertEqual(self.canvas._overlays.overlays("v-curves"), ())
        self.assertEqual(self.controller.disposed, 1)
        self.assertEqual(self.controller.overlay_artists, ())
        self.assertIsNone(self.controller._canvas)
        self.assertIsNone(self.controller.map_viewport_to_data(100.0, 100.0))
        self.assertIsNone(self.canvas.map_2d_data_to_viewport("v-curves", 1.0, 1.0))
        self.assertFalse(self.controller._filter_qt_event(widget, QKeyEvent(
            QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier
        )))
        self.assertIsNotNone(self.projection.widget())


if __name__ == "__main__":
    unittest.main()
