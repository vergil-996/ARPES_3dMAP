# -*- coding: utf-8 -*-
"""曲线页缩放 / 平移 / 缩略图：三类宿主接入、画布服务按视图转发与工具栏控件。"""
from __future__ import annotations

import os
import unittest
from dataclasses import replace
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from matplotlib.backend_bases import MouseEvent
from PyQt5.QtCore import QEvent, QPoint, QPointF, Qt
from PyQt5.QtGui import QKeyEvent, QMouseEvent, QPixmap, QWheelEvent
from PyQt5.QtWidgets import QApplication, QToolButton, QWidget

from bandscope.builtin.canvas import context_menu as canvas_context_menu
from bandscope.builtin.canvas.curve_zoom_toolbar import (
    create_curve_zoom_reset_button,
    create_curve_zoom_tool,
)
from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.surfaces import BuiltinSurface2D
from bandscope.builtin.canvas.topics import CANVAS_CURVE_ZOOM_CHANGED_TOPIC
from bandscope.builtin.spectral_analysis.providers import CurvesViewController
from bandscope.contracts.canvas import EventAction, Line2D
from bandscope.contracts.errors import StalePluginInstanceError
from bandscope.contracts.services import CORE_CANVAS, EXT_UI_SLOTS
from bandscope.contracts.ui import (
    AnchorSpec,
    SlotContribution,
    VisibilityPredicate,
    WorkspaceContext,
)
from bandscope.ui.curve_zoom_view import THUMBNAIL_IMAGE_SIZE
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakePageProvider,
    ensure_app,
    install_harness_extension_owners,
    make_curve_snapshot,
    make_map_snapshot,
    make_page,
)
from tests.support.plugin2_harness import HarnessKernel


def _send(canvas, axes, name, data_x, data_y, **kwargs):
    """在数据坐标处合成一个 matplotlib 事件并派发。"""
    px, py = axes.transData.transform((data_x, data_y))
    event = MouseEvent(name, canvas, float(px), float(py), **kwargs)
    canvas.callbacks.process(name, event)
    return event


def _qt_wheel(canvas, axes, data_x, data_y, delta=120):
    """向画布控件发送一个真实的 Qt 滚轮事件（走宿主事件过滤器）。"""
    px, py = axes.transData.transform((data_x, data_y))
    ratio = float(canvas.devicePixelRatioF())
    qt_x = float(px) / ratio
    qt_y = float(canvas.height()) - float(py) / ratio
    event = QWheelEvent(
        QPointF(qt_x, qt_y),
        QPointF(qt_x, qt_y),
        QPoint(0, 0),
        QPoint(0, int(delta)),
        int(delta),
        Qt.Vertical,
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
    )
    QApplication.sendEvent(canvas, event)
    return event


def _wheel_widget(widget, delta=120):
    """向控件发送一个真实的 Qt 滚轮事件。"""
    pos = QPointF(widget.width() / 2.0, widget.height() / 2.0)
    event = QWheelEvent(
        pos,
        widget.mapToGlobal(pos.toPoint()),
        QPoint(0, 0),
        QPoint(0, int(delta)),
        int(delta),
        Qt.Vertical,
        Qt.NoButton,
        Qt.NoModifier,
        Qt.NoScrollPhase,
    )
    return QApplication.sendEvent(widget, event)


def _qt_drag(widget, start, end):
    for phase, point, button, buttons in (
        (QEvent.MouseButtonPress, start, Qt.LeftButton, Qt.LeftButton),
        (QEvent.MouseMove, end, Qt.NoButton, Qt.LeftButton),
        (QEvent.MouseButtonRelease, end, Qt.LeftButton, Qt.NoButton),
    ):
        QApplication.sendEvent(widget, QMouseEvent(phase, QPointF(*point), button, buttons, Qt.NoModifier))


def _probe_button(parent, ctx):
    """工具栏布局测试用的占位控件（代表锚定在「显示坐标」之后的切片定标项）。"""
    return QToolButton(parent if isinstance(parent, QWidget) else None)


def _curves_builder(page, data, cancel):
    x = np.linspace(0.0, 10.0, 101)
    return {
        "curves": [
            {"x_data": x, "y_data": np.sin(x), "label": "A"},
            {"x_data": x, "y_data": np.cos(x), "label": "B"},
        ],
        "title": "对比",
        "x_axis_key": "E",
        "xlabel": "E",
        "ylabel": "I",
    }


class BuiltinSurface2DCurveZoomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.surface = BuiltinSurface2D(view_id="v1")
        self.addCleanup(self.surface.dispose)
        self.x = np.linspace(0.0, 10.0, 101)
        self.y = np.sin(self.x)
        self.surface.render_curve(self.x, self.y, x_label="E", y_label="I", name="EDC")
        self.base_x = tuple(self.surface.ax.get_xlim())
        self.base_y = tuple(self.surface.ax.get_ylim())

    def test_single_curve_page_zooms_pans_and_resets(self):
        snapshot = self.surface.curve_zoom_snapshot()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["baseline"], [*self.base_x, *self.base_y])
        # 滚轮以光标为中心放大。
        anchor_fraction = (2.0 - self.base_x[0]) / (self.base_x[1] - self.base_x[0])
        _send(self.surface.canvas, self.surface.ax, "scroll_event", 2.0, 0.0, step=1.0, button="up")
        x0, x1 = self.surface.ax.get_xlim()
        self.assertAlmostEqual(x1 - x0, (self.base_x[1] - self.base_x[0]) / 1.25)
        # 光标在窗口里的相对位置不变。
        self.assertAlmostEqual((2.0 - x0) / (x1 - x0), anchor_fraction, places=6)
        # 缩略图可见，矩形框随窗口缩小。
        thumbnail = self.surface._curve_zoom.thumbnail
        self.assertFalse(thumbnail.isHidden())
        _left, _top, width, _height = thumbnail.window_rect
        self.assertLess(width, THUMBNAIL_IMAGE_SIZE)
        # 左键拖动平移。
        _send(self.surface.canvas, self.surface.ax, "button_press_event", 5.0, 0.0, button=1)
        _send(self.surface.canvas, self.surface.ax, "motion_notify_event", 3.0, 0.0, button=1)
        _send(self.surface.canvas, self.surface.ax, "button_release_event", 3.0, 0.0, button=1)
        moved = self.surface.curve_zoom_snapshot()["window"]
        self.assertGreater(moved[0], x0)
        # 设定倍率（小于 1 的纵轴倍率夹到 1.0）。
        self.assertTrue(self.surface.set_curve_zoom_ratio(4.0, 0.5))
        self.assertEqual(self.surface.curve_zoom_snapshot()["requested"], [4.0, 1.0])
        # 复位回到放大前的视图，设定倍率保留。
        self.assertTrue(self.surface.reset_curve_zoom())
        self.assertAlmostEqual(self.surface.ax.get_xlim()[0], self.base_x[0])
        self.assertAlmostEqual(self.surface.ax.get_xlim()[1], self.base_x[1])
        self.assertAlmostEqual(self.surface.ax.get_ylim()[0], self.base_y[0])
        self.assertEqual(self.surface.curve_zoom_snapshot()["requested"], [4.0, 1.0])

    def test_single_finite_pair_has_marker_and_nonzero_zoom_extent(self):
        for x, y in (([0.0], [0.0]), ([-1, 0, 1], [np.nan, 3, np.nan])):
            with self.subTest(y=y):
                self.surface.render_curve(x, y)
                self.assertEqual(self.surface.ax.lines[0].get_marker(), "o")
                snapshot = self.surface.curve_zoom_snapshot()
                self.assertTrue(snapshot["available"])
                left, right, bottom, top = snapshot["window"]
                self.assertLess(left, 0.0)
                self.assertGreater(right, 0.0)
                self.assertLess(bottom, np.nanmax(y))
                self.assertGreater(top, np.nanmax(y))
        self.surface.render_curve(self.x, self.y)
        self.assertEqual(self.surface.ax.lines[0].get_marker(), "None")

    def test_same_page_rerender_keeps_ratio_and_page_switch_resets(self):
        self.surface.set_curve_zoom_ratio(2.0, 2.0)
        self.surface.render_curve(self.x, self.y * 2.0)
        self.assertEqual(self.surface.curve_zoom_snapshot()["requested"], [2.0, 2.0])
        self.surface.set_page_context("p2")
        self.surface.render_curve(self.x, self.y)
        self.assertEqual(self.surface.curve_zoom_snapshot()["requested"], [1.0, 1.0])
        self.assertEqual(self.surface.curve_zoom_snapshot()["effective"], [1.0, 1.0])

    def test_map_page_has_no_curve_zoom(self):
        self.surface.set_render_model(make_map_snapshot())
        self.assertFalse(self.surface.curve_zoom_snapshot()["available"])
        self.assertTrue(self.surface._curve_zoom.thumbnail.isHidden())
        self.assertFalse(self.surface.set_curve_zoom_ratio(2.0, 2.0))
        self.assertFalse(self.surface.reset_curve_zoom())

    def test_router_consumed_events_do_not_zoom(self):
        state = {"action": EventAction.PASS_THROUGH}
        seen = []
        self.surface.set_event_sink(
            lambda view_id, event: (seen.append(event), state["action"])[1],
            lambda: False,
        )
        before = self.surface.curve_zoom_snapshot()["window"]
        # 路由工具消费事件：画布事件过滤器吞掉，缩放 / 平移不介入。
        state["action"] = EventAction.CONSUME
        _qt_wheel(self.surface.canvas, self.surface.ax, 5.0, 0.0)
        self.assertEqual(self.surface.curve_zoom_snapshot()["window"], before)
        self.assertTrue(seen)
        # 工具不消费：缩放生效。
        state["action"] = EventAction.PASS_THROUGH
        _qt_wheel(self.surface.canvas, self.surface.ax, 5.0, 0.0)
        self.assertNotEqual(self.surface.curve_zoom_snapshot()["window"], before)

    def test_thumbnail_button_follows_router_consumption(self):
        """宿主事件桥先于缩略图过滤器：路由工具 CONSUME 时按钮不响应。"""
        thumbnail = self.surface._curve_zoom.thumbnail
        button = thumbnail._collapse_button_rect()
        target = QPointF(
            thumbnail.pos().x() + button.center().x(),
            thumbnail.pos().y() + button.center().y(),
        )

        def _press():
            return QApplication.sendEvent(
                self.surface.canvas,
                QMouseEvent(
                    QEvent.MouseButtonPress, target, Qt.LeftButton, Qt.LeftButton, Qt.NoModifier
                ),
            )

        self.surface.set_event_sink(lambda view_id, event: EventAction.CONSUME, lambda: False)
        self.assertFalse(thumbnail.collapsed)
        _press()
        self.assertFalse(thumbnail.collapsed)
        self.surface.set_event_sink(
            lambda view_id, event: EventAction.PASS_THROUGH, lambda: False
        )
        _press()
        self.assertTrue(thumbnail.collapsed)

    def test_listener_reports_changes(self):
        seen = []
        self.surface.set_curve_zoom_listener(seen.append)
        _send(self.surface.canvas, self.surface.ax, "scroll_event", 5.0, 0.0, step=1.0, button="up")
        self.assertTrue(seen)
        self.assertAlmostEqual(seen[-1]["effective"][0], 1.25)
        self.surface.set_curve_zoom_listener(None)
        count = len(seen)
        self.surface.reset_curve_zoom()
        self.assertEqual(len(seen), count)


class CurvesViewControllerZoomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.page = SimpleNamespace(page_id="p-curves", title="对比", provenance={"params": {}})
        self.parent = QWidget()
        self.addCleanup(self.parent.deleteLater)
        self.controller = CurvesViewController("v", self.page, self.parent, None, _curves_builder)
        self.addCleanup(self.controller.dispose)
        self.base_x = tuple(self.controller._axes.get_xlim())
        self.base_y = tuple(self.controller._axes.get_ylim())

    def test_multi_curve_page_zooms_and_resets(self):
        snapshot = self.controller.curve_zoom_snapshot()
        self.assertTrue(snapshot["available"])
        self.assertEqual(snapshot["baseline"], [*self.base_x, *self.base_y])
        _send(
            self.controller._canvas, self.controller._axes,
            "scroll_event", 2.0, 0.0, step=1.0, button="up",
        )
        x0, x1 = self.controller._axes.get_xlim()
        self.assertAlmostEqual(x1 - x0, (self.base_x[1] - self.base_x[0]) / 1.25)
        self.assertFalse(self.controller._curve_zoom.thumbnail.isHidden())
        self.assertTrue(self.controller.set_curve_zoom_ratio(2.0, 3.0))
        self.assertEqual(self.controller.curve_zoom_snapshot()["requested"], [2.0, 3.0])
        self.assertTrue(self.controller.reset_curve_zoom())
        self.assertAlmostEqual(self.controller._axes.get_xlim()[0], self.base_x[0])
        self.assertAlmostEqual(self.controller._axes.get_xlim()[1], self.base_x[1])
        # 同页刷新保留倍率。
        self.controller.on_page_updated(self.page)
        self.assertEqual(self.controller.curve_zoom_snapshot()["requested"], [2.0, 3.0])


class CanvasServiceCurveZoomTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.events = []
        self.instance.context.subscribe(
            CANVAS_CURVE_ZOOM_CHANGED_TOPIC, lambda payload: self.events.append(dict(payload))
        )
        self.providers = [
            FakePageProvider("probe:curve1d", surface_kind="1d", model=make_curve_snapshot()),
            FakePageProvider(
                "probe:curves",
                surface_kind="custom_widget",
                controller_factory=lambda view_id, page, parent, ctx: CurvesViewController(
                    view_id, page, parent, None, _curves_builder
                ),
            ),
            FakePageProvider("probe:map2d", surface_kind="2d", model=make_map_snapshot()),
        ]
        self.kernel.activate(ContribPlugin(page_types=self.providers), plugin_id="probe.pages")
        self.canvas.attach_view(
            "v1", make_page("p1", "probe:curve1d", "probe.pages", source_id="s1"), QWidget()
        )
        self.canvas.attach_view(
            "v2", make_page("p2", "probe:curves", "probe.pages", source_id="s1"), QWidget()
        )
        self.canvas.attach_view(
            "v3", make_page("p3", "probe:map2d", "probe.pages", source_id="s1"), QWidget()
        )
        # 内置 1D 面的曲线由渲染模型触发；这里显式应用一次，结果确定。
        self.canvas._views["v1"].surface.set_render_model(make_curve_snapshot())

    def test_zoomed_curve_vertical_line_hit_precedes_pan_on_both_hosts(self):
        """真实 Qt 事件先由竖线工具处理，拖出坐标轴仍可定位，拖空白处照常平移。"""
        seen = []
        dragging = False

        def pointer(event):
            nonlocal dragging
            seen.append(event)
            if event.phase == "press":
                dragging = event.hit_overlay_id == "boundary"
            action = EventAction.CONSUME if dragging else EventAction.PASS_THROUGH
            if event.phase in ("release", "cancel"):
                dragging = False
            return action

        tool = SimpleNamespace(
            tool_id="probe:vertical_line", on_activate=lambda view_id: None,
            on_deactivate=lambda view_id, reason: None, on_pointer_event=pointer,
        )
        self.kernel.activate(
            ContribPlugin(canvas_tools=[SimpleNamespace(tool_id=tool.tool_id, tool=tool)]),
            plugin_id="probe.lines",
        )
        single = self.canvas._views["v1"].surface
        multiple = self.canvas._views["v2"].controller.controller
        multiple.on_page_updated(
            replace(self.canvas._views["v2"].page, provenance={"params": {"e_flipped": True}})
        )
        mirrored_axis = multiple._axes.lines[0].get_xdata()
        self.assertGreater(mirrored_axis[0], mirrored_axis[-1])
        for view_id, widget in (("v1", single.canvas), ("v2", multiple._canvas)):
            with self.subTest(view_id=view_id):
                self.assertTrue(self.canvas.set_curve_zoom_ratio(view_id, 2.0, 2.0))
                snapshot = self.canvas.curve_zoom_snapshot(view_id)
                left, right, bottom, top = snapshot["window"]
                low, high = snapshot["baseline"][2:]
                x = left + (right - left) * 0.35
                target = left + (right - left) * 0.7
                layer = self.canvas.acquire_overlay_layer(view_id, "limits", owner_plugin_id="probe.lines")
                layer.add(Line2D("boundary", (x, low), (x, high)))
                self.assertTrue(self.canvas.activate_tool(view_id, tool.tool_id))
                seen.clear()
                y = bottom + (top - bottom) * 0.15
                start = self.canvas.map_2d_data_to_viewport(view_id, x, y)
                end = self.canvas.map_2d_data_to_viewport(view_id, target, top + (top - bottom) * 0.05)
                _qt_drag(widget, start, end)
                self.assertEqual([e.phase for e in seen], ["press", "move", "release"])
                self.assertEqual(seen[0].hit_overlay_id, "boundary")
                self.assertAlmostEqual(seen[0].data_xy[0], x)
                self.assertFalse(seen[1].in_axes)
                self.assertAlmostEqual(seen[1].data_xy[0], target)
                self.assertEqual(self.canvas.curve_zoom_snapshot(view_id)["window"], snapshot["window"])
                # 未命中竖线的按下必须留给 Matplotlib 的平移逻辑。
                blank = self.canvas.map_2d_data_to_viewport(view_id, target, y)
                _qt_drag(widget, blank, start)
                self.assertNotEqual(self.canvas.curve_zoom_snapshot(view_id)["window"], snapshot["window"])
                QApplication.sendEvent(widget, QKeyEvent(QEvent.KeyPress, Qt.Key_Escape, Qt.NoModifier))
                self.assertIsNone(self.canvas.active_tool(view_id))

    def test_service_forwards_to_curve_hosts_and_publishes_topic(self):
        self.assertTrue(self.canvas.curve_zoom_snapshot("v1")["available"])
        self.assertTrue(self.canvas.curve_zoom_snapshot("v2")["available"])
        self.assertFalse(self.canvas.curve_zoom_snapshot("v3")["available"])
        self.assertIsNone(self.canvas.curve_zoom_snapshot("missing"))
        self.assertTrue(self.canvas.set_curve_zoom_ratio("v1", 3.0, 2.0))
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], [3.0, 2.0])
        self.assertEqual(self.events[-1]["view_id"], "v1")
        self.assertEqual(self.events[-1]["snapshot"]["requested"], [3.0, 2.0])
        # 多曲线自定义页同样可转发：先放大再复位。
        self.assertTrue(self.canvas.set_curve_zoom_ratio("v2", 2.0, 2.0))
        self.assertNotEqual(
            self.canvas.curve_zoom_snapshot("v2")["window"],
            self.canvas.curve_zoom_snapshot("v2")["baseline"],
        )
        self.assertTrue(self.canvas.reset_curve_zoom("v2"))
        self.assertEqual(
            self.canvas.curve_zoom_snapshot("v2")["window"],
            self.canvas.curve_zoom_snapshot("v2")["baseline"],
        )
        self.assertEqual(self.events[-1]["view_id"], "v2")
        self.assertFalse(self.canvas.set_curve_zoom_ratio("v3", 2.0, 2.0))
        self.assertFalse(self.canvas.reset_curve_zoom("missing"))

    def test_toolbar_widgets_follow_focused_view(self):
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        tool = create_curve_zoom_tool(parent, self.instance.context)
        reset = create_curve_zoom_reset_button(parent, self.instance.context)
        self.addCleanup(tool.deleteLater)
        self.addCleanup(reset.deleteLater)
        # 没有聚焦视图：两个控件都不可用。
        self.assertFalse(tool.isEnabled())
        self.assertFalse(reset.isEnabled())
        self.canvas.set_view_focused("v1", True)
        self.assertTrue(tool.isEnabled())
        self.assertTrue(reset.isEnabled())
        self.assertEqual(tool.panel.edit.text(), "1.00")
        # 点击置黑并呼出输入框。
        tool.toggle_panel()
        self.assertTrue(tool.panel.isVisible())
        self.assertTrue(tool.toggle_button.isChecked())
        # 纵轴 ÷ 横轴 = 4：较小轴（横轴）固定 1×，只放大纵轴。
        tool.panel.edit.setText("4")
        tool.panel.commit_pending()
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], [1.0, 4.0])
        self.assertEqual(tool.panel.edit.text(), "4.00")
        # 比例小于 1：只放大横轴。
        tool.panel.edit.setText("0.5")
        tool.panel.commit_pending()
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], [2.0, 1.0])
        self.assertEqual(tool.panel.edit.text(), "0.50")
        # 无效输入不提交，回显当前比例。
        tool.panel.edit.setText("abc")
        tool.panel.commit_pending()
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], [2.0, 1.0])
        self.assertEqual(tool.panel.edit.text(), "0.50")
        # 再次点击收起。
        tool.toggle_panel()
        self.assertFalse(tool.panel.isVisible())
        self.assertFalse(tool.toggle_button.isChecked())
        # 复位按钮回到放大前的视图，设定倍率保留。
        reset.click()
        snapshot = self.canvas.curve_zoom_snapshot("v1")
        self.assertEqual(snapshot["requested"], [2.0, 1.0])
        self.assertEqual(snapshot["window"], snapshot["baseline"])
        # 切到没有缩放能力的 2D 视图：控件自行禁用并收起面板。
        tool.toggle_panel()
        self.canvas.set_view_focused("v1", False)
        self.canvas.set_view_focused("v3", True)
        self.assertFalse(tool.isEnabled())
        self.assertFalse(reset.isEnabled())
        self.assertFalse(tool.panel.isVisible())

    def test_retired_service_proxy_is_not_used_after_hot_switch(self):
        class Stale:
            def __getattr__(self, name):
                raise StalePluginInstanceError("retired")

        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        self.canvas.set_view_focused("v1", True)
        tool = create_curve_zoom_tool(parent, self.instance.context)
        reset = create_curve_zoom_reset_button(parent, self.instance.context)
        self.assertTrue(tool.isEnabled() and reset.isEnabled())
        tool._service = reset._service = Stale()
        tool._on_focus_changed()
        reset._sync_enabled()
        tool._on_panel_committed()
        reset._on_clicked()
        self.assertFalse(tool.isEnabled() or reset.isEnabled())

    def test_panel_paints_without_crashing(self):
        """面板真实上屏绘制：曾因 QRect.adjusted 收到 float 而 qFatal 中止进程。"""
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        tool = create_curve_zoom_tool(parent, self.instance.context)
        self.addCleanup(tool.deleteLater)
        self.canvas.set_view_focused("v1", True)
        tool.toggle_panel()
        panel = tool.panel
        self.assertTrue(panel.isVisible())
        pixmap = QPixmap(panel.size())
        panel.render(pixmap)  # 触发真实 paintEvent
        self.assertFalse(pixmap.isNull())

    def test_panel_wheel_steps_the_digit_under_the_cursor(self):
        """滚轮按光标所在数位增减：个位 ±1、十分位 ±0.1、百分位 ±0.01。"""
        parent = QWidget()
        self.addCleanup(parent.deleteLater)
        tool = create_curve_zoom_tool(parent, self.instance.context)
        self.addCleanup(tool.deleteLater)
        self.canvas.set_view_focused("v1", True)
        tool.toggle_panel()
        edit = tool.panel.edit
        self.assertEqual(edit.text(), "1.00")

        # 个位：1.00 → 2.00（较小轴固定 1×，只放大纵轴），光标留在原位。
        edit.setCursorPosition(0)
        self.assertTrue(_wheel_widget(edit, 120))
        self.assertEqual(edit.text(), "2.00")
        self.assertEqual(edit.cursorPosition(), 0)
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], [1.0, 2.0])

        # 十分位：2.00 → 2.10。
        edit.setCursorPosition(2)
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "2.10")
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], [1.0, 2.1])

        # 百分位：2.10 → 2.11，再向下一格回到 2.10。
        edit.setCursorPosition(3)
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "2.11")
        _wheel_widget(edit, -120)
        self.assertEqual(edit.text(), "2.10")

        # 光标在小数点上：取左侧最近的数字（个位）→ 3.10。
        edit.setCursorPosition(1)
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "3.10")

        # 光标在文本末尾：取最后一位（百分位）→ 3.11。
        edit.setCursorPosition(len(edit.text()))
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "3.11")

        # 更高精度不丢：千分位步进后回显仍是三位小数。
        edit.setText("1.234")
        edit.setCursorPosition(len(edit.text()))
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "1.235")
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], [1.0, 1.235])

        # 个位向下滚到 0 或以下：不动。
        before = self.canvas.curve_zoom_snapshot("v1")["requested"]
        edit.setText("1.00")
        edit.setCursorPosition(0)
        _wheel_widget(edit, -120)
        self.assertEqual(edit.text(), "1.00")
        self.assertEqual(self.canvas.curve_zoom_snapshot("v1")["requested"], before)

        # 进位后光标仍停在同一位：9.99 的百分位连滚两格 → 10.00 → 10.01。
        edit.setText("9.99")
        edit.setCursorPosition(3)
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "10.00")
        # 「10.00」的百分位下标是 4：光标被重新放回同一位，而不是留在旧下标 3。
        self.assertEqual(edit.cursorPosition(), 4)
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "10.01")

        # 触控板小增量：累计到 120 才走一步。
        edit.setText("1.00")
        edit.setCursorPosition(2)
        _wheel_widget(edit, 40)
        self.assertEqual(edit.text(), "1.00")
        _wheel_widget(edit, 40)
        self.assertEqual(edit.text(), "1.00")
        _wheel_widget(edit, 40)
        self.assertEqual(edit.text(), "1.10")

        # 交替的小增量互相抵消：不走步。
        edit.setText("1.00")
        edit.setCursorPosition(2)
        _wheel_widget(edit, 40)
        _wheel_widget(edit, -40)
        self.assertEqual(edit.text(), "1.00")

        # 输入不是数字：不动。
        edit.setText("abc")
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "abc")

        # 科学计数法不猜数位：滚轮不动。
        edit.setText("1e-3")
        _wheel_widget(edit, 120)
        self.assertEqual(edit.text(), "1e-3")

    def test_toolbar_contributions_only_on_curve_pages(self):
        items = {
            item.item_id: item
            for item in self.instance.context.contributions(EXT_UI_SLOTS)
            if item.slot_id == "canvas.floating_toolbar"
        }
        zoom = items["builtin.canvas:curve_zoom"]
        reset = items["builtin.canvas:reset_curve_zoom"]
        self.assertEqual(zoom.anchor.relative_to, "anchor:tool.axes")
        self.assertEqual(zoom.anchor.position, "after")
        self.assertEqual(reset.anchor.relative_to, "anchor:tool.reset")
        self.assertEqual(reset.anchor.position, "after")
        for item in (zoom, reset):
            self.assertIsNone(getattr(item.widget_factory, "__self__", None))
            for kind, view_id in (("1d", "v1"), ("custom", "v2")):
                self.canvas.set_view_focused(view_id, True)
                context = WorkspaceContext(view_kind=kind, view_id=view_id, has_source=True)
                self.assertTrue(item.when.matches(context), (item.item_id, kind))
                self.assertTrue(item.enabled_when.matches(context), (item.item_id, kind))
                self.assertFalse(item.enabled_when.matches(WorkspaceContext(view_kind=kind)))
            for kind in ("2d", "3d", "empty", ""):
                context = WorkspaceContext(view_kind=kind)
                self.assertFalse(item.when.matches(context), (item.item_id, kind))
                self.assertFalse(item.enabled_when.matches(context), (item.item_id, kind))
        # 「显示坐标」只在 3D 视图出现；旧的 show_axes_visible 谓词已删除。
        axes = items["anchor:tool.axes"]
        self.assertTrue(axes.when.matches(WorkspaceContext(view_kind="3d")))
        for kind in ("2d", "1d", "custom", "empty"):
            self.assertFalse(axes.when.matches(WorkspaceContext(view_kind=kind)), kind)
        self.assertFalse(hasattr(canvas_context_menu, "show_axes_visible"))


class FloatingToolbarLayoutTests(unittest.TestCase):
    """工具栏按页面类型收敛后，隐藏的锚点项不占位、其后的贡献项照常显示。"""

    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.instance = self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.contributions = list(self.instance.context.contributions(EXT_UI_SLOTS))
        self.calibration_like = SlotContribution(
            item_id="probe:calibration_like",
            slot_id="canvas.floating_toolbar",
            anchor=AnchorSpec(relative_to="anchor:tool.axes", position="after"),
            order=50.0,
            when=VisibilityPredicate(view_kinds=("1d", "2d", "3d")),
            widget_factory=_probe_button,
        )
        self.context = WorkspaceContext(
            view_kind="1d", page_kind="builtin:edc_curve", has_source=True
        )

    def _host(self):
        from bandscope.builtin.shell.slots import SlotHost

        contributions = self.contributions + [self.calibration_like]
        outer = self

        class _Service:
            logger = None

            def workspace_context(self):
                return outer.context

            def slot_contributions(self, slot_id):
                return [item for item in contributions if item.slot_id == slot_id]

            def _resolve_contribution_context(self, extension_point, item):
                return outer.instance.context

        host = SlotHost(_Service(), "canvas.floating_toolbar")
        self.addCleanup(host.deleteLater)
        host.refresh()
        return host

    def test_curve_page_hides_axes_and_keeps_following_items_without_gap(self):
        host = self._host()
        self.assertFalse(host.entry_visible("anchor:tool.axes"))
        self.assertTrue(host.entry_visible("builtin.canvas:curve_zoom"))
        self.assertTrue(host.entry_visible("builtin.canvas:reset_curve_zoom"))
        self.assertTrue(host.entry_visible("probe:calibration_like"))
        # 锚点自身项隐藏后，锚点单元整体隐藏，不留空隙。
        self.assertTrue(host.anchor_cell("anchor:tool.axes").isHidden())
        layout = host.layout()
        zoom = host.widgets_for_item("builtin.canvas:curve_zoom")[0]
        calibration = host.widgets_for_item("probe:calibration_like")[0]
        self.assertGreater(layout.indexOf(calibration), layout.indexOf(zoom))
        for index in range(layout.count()):
            widget = layout.itemAt(index).widget()
            if widget is None or not isinstance(widget, type(host.anchor_cell("anchor:tool.axes"))):
                continue
            # 布局里可见的锚点单元必须确有可见内容。
            if not widget.isHidden():
                self.assertTrue(
                    any(
                        not child.isHidden()
                        for child in widget.findChildren(QWidget)
                        if child.parentWidget() is widget
                    ),
                    widget.anchor_id,
                )

    def test_2d_page_hides_axes_and_curve_tools(self):
        self.context = WorkspaceContext(view_kind="2d", page_kind="builtin:home", has_source=True)
        host = self._host()
        self.assertFalse(host.entry_visible("anchor:tool.axes"))
        self.assertFalse(host.entry_visible("builtin.canvas:curve_zoom"))
        self.assertFalse(host.entry_visible("builtin.canvas:reset_curve_zoom"))
        self.assertTrue(host.entry_visible("probe:calibration_like"))
        self.assertTrue(host.anchor_cell("anchor:tool.axes").isHidden())

    def test_3d_page_shows_axes_and_hides_curve_tools(self):
        self.context = WorkspaceContext(view_kind="3d", page_kind="builtin:home", has_source=True)
        host = self._host()
        self.assertTrue(host.entry_visible("anchor:tool.axes"))
        self.assertFalse(host.entry_visible("builtin.canvas:curve_zoom"))
        self.assertFalse(host.entry_visible("builtin.canvas:reset_curve_zoom"))
        self.assertFalse(host.anchor_cell("anchor:tool.axes").isHidden())


if __name__ == "__main__":
    unittest.main()
