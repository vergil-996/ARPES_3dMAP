"""真实内核与槽位上的曲线控制。页型通过普通插件上下文工作，观察端操作 Qt 控件。"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import numpy as np
from matplotlib.backend_bases import MouseEvent
from matplotlib.figure import Figure

from bandscope.contracts.data import Curve
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_CANVAS, CORE_SHELL, CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.ui.curve_zoom_view import CurveZoomController
from bandscope.ui.mpl_canvas import BandScopeFigureCanvas
from tests.plugins._official_support import (
    REPO_ROOT, activate_plugin_dir, boot_runtime, ensure_app, process_events,
)


X = np.arange(5.)
Y = np.array([0., 1., -1., 2., 0.])


class _Plot:
    def __init__(self, parent, mode):
        figure = Figure(figsize=(4, 3))
        self.canvas = BandScopeFigureCanvas(figure)
        self.canvas.setParent(parent)
        self.ax = figure.add_subplot(111)
        self.zoom = CurveZoomController(self.canvas, self.ax)
        self.disposed = 0
        self.listener = None
        if mode == "local":
            self.curve_zoom_snapshot = None
        if mode in ("local", "reader", "reset"):
            self.set_curve_zoom_ratio = None
        if mode in ("local", "reader", "writer"):
            self.reset_curve_zoom = None
        if mode in ("local", "reader", "silent"):
            self.set_curve_zoom_listener = None
        if mode != "async":
            self.render()

    def render(self):
        self.ax.clear()
        self.ax.plot(X, Y)
        self.zoom.capture_baseline(new_page=True, series=((X, Y),))
        self.canvas.draw()

    def wheel(self):
        px, py = self.ax.transAxes.transform((.5, .5))
        event = MouseEvent("scroll_event", self.canvas, px, py, step=1, button="up")
        self.canvas.callbacks.process(event.name, event)

    def widget(self):
        return self.canvas

    def curve_zoom_snapshot(self):
        return self.zoom.snapshot()

    def set_curve_zoom_ratio(self, ratio_x, ratio_y):
        return self.zoom.set_ratio(ratio_x, ratio_y)

    def reset_curve_zoom(self):
        return self.zoom.reset()

    def set_curve_zoom_listener(self, listener):
        self.listener = listener
        self.zoom.set_listener(listener)

    def export_view_state(self):
        return {}

    def restore_view_state(self, state):
        pass

    def dispose(self):
        self.disposed += 1
        self.zoom.dispose()


class _Provider:
    requires_source = False
    can_duplicate = True
    export_formats = ()

    def __init__(self, surface_kind):
        self.surface_kind = surface_kind
        self.display_name = surface_kind
        self.page_kind = "labzoom:" + surface_kind
        self.views = {}

    def create_initial_params(self, init_args, ctx):
        return dict(init_args["params"])

    def compute_render_model(self, page, data, cancel):
        return Curve(X, Y)

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        if self.surface_kind == "custom_widget":
            self.views[view_id] = _Plot(parent_widget, page.provenance["params"]["mode"])
            return self.views[view_id]
        return None

    def serialize_page(self, page):
        return dict(page.provenance["params"])

    def deserialize_page(self, payload, schema_version):
        return dict(payload)


class _Plugin(BandScopePlugin):
    def activate(self, ctx):
        self.workspace = ctx.get_service(CORE_WORKSPACE)
        self.canvas = ctx.get_service(CORE_CANVAS)
        self.custom = _Provider("custom_widget")
        ctx.contribute(EXT_PAGE_TYPES, self.custom)
        ctx.contribute(EXT_PAGE_TYPES, _Provider("1d"))

    def deactivate(self):
        pass


class ZoomRuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="zoom-runtime-")
        self.addCleanup(tmp.cleanup)
        self.runtime, receipt = boot_runtime(Path(tmp.name))
        self.addCleanup(process_events, self.app)
        self.addCleanup(self.runtime.shutdown)
        self.assertTrue(receipt.ok, receipt.to_dict())
        self.plugin = _Plugin()
        self.runtime.activate_plugin_object(self.plugin, plugin_id="labzoom")
        self.ws = self.plugin.workspace
        self.canvas = self.plugin.canvas
        shell = self.runtime.services.lookup(CORE_SHELL)
        shell.ensure_window().show()
        process_events(self.app)
        self.host = shell.slot_host("canvas.floating_toolbar")
        self.tool = self.host.widgets_for_item("builtin.canvas:curve_zoom")[0]
        self.reset = self.host.widgets_for_item("builtin.canvas:reset_curve_zoom")[0]

    def open(self, kind="labzoom:custom_widget", **params):
        result = self.ws.create_page(kind, params=params, open_view=True, activate=True)
        self.assertTrue(result.ok and result.view_opened, result)
        process_events(self.app)
        return result.view_id

    def edit(self, value):
        if not self.tool.panel.isVisible():
            self.tool.toggle_button.click()
        self.assertTrue(self.tool.panel.isVisible())
        self.tool.panel.edit.setText(str(value))
        self.tool.panel.edit.editingFinished.emit()
        process_events(self.app)

    def limits(self, view):
        return self.canvas.viewport_snapshot(view)["limits"]

    def test_optional_methods_independent_and_local_wheel_not_gated(self):
        for mode, write, reset in (
            ("reader", False, False), ("local", False, False), ("reset", False, True),
            ("writer", True, False), ("silent", True, True),
        ):
            with self.subTest(mode=mode):
                view = self.open(mode=mode)
                plot = self.plugin.custom.views[view]
                self.assertTrue(self.host.entry_visible("builtin.canvas:curve_zoom"))
                self.assertEqual(self.tool.isEnabled(), write)
                self.assertEqual(self.reset.isEnabled(), reset)
                plot.wheel()
                self.assertEqual(plot.zoom.snapshot()["effective"], [1.25, 1.25])
                if write:
                    self.edit(4)
                    self.assertEqual(plot.zoom.snapshot()["effective"], [1.25, 5.])
                else:
                    self.tool.toggle_button.click()
                    self.assertFalse(self.tool.panel.isVisible())
                self.reset.click()
                self.assertEqual(plot.zoom.state.at_baseline(), reset)
                if mode == "silent":
                    self.assertIn("1.00×", self.tool.panel.effective_label.text())

    def test_async_first_frame_focus_reset_and_no_cross_view_write(self):
        v = self.open(mode="async")
        plot = self.plugin.custom.views[v]
        self.assertFalse(self.tool.isEnabled() or self.reset.isEnabled())
        plot.render()
        self.assertTrue(self.tool.isEnabled() and self.reset.isEnabled())
        plot.wheel()
        self.edit(4)
        snapshot = plot.zoom.snapshot()
        np.testing.assert_allclose(snapshot["effective"], [1.25, 5.])
        np.testing.assert_allclose(snapshot["window"], [*plot.ax.get_xlim(), *plot.ax.get_ylim()])
        np.testing.assert_allclose(self.limits(v)["ylim"], [.17, .83])
        self.assertIn("5.00×", self.tool.panel.effective_label.text())
        self.reset.click()
        self.assertEqual(plot.zoom.snapshot()["window"], snapshot["baseline"])
        self.assertEqual(plot.zoom.snapshot()["requested"], [1., 4.])
        self.assertEqual(plot.zoom.snapshot()["effective"], [1., 1.])
        self.assertEqual(self.tool.panel.edit.text(), "4.00")
        plot.zoom.clear()
        self.assertFalse(self.tool.isEnabled() or self.reset.isEnabled() or self.tool.panel.isVisible())
        plot.render()
        self.assertTrue(self.tool.isEnabled() and self.reset.isEnabled())
        other = self.open("labzoom:1d")
        self.canvas.set_view_focused(v, True)
        self.assertEqual(self.ws.active_view().view_id, other)
        self.edit(.5)
        np.testing.assert_allclose(self.limits(other)["xlim"], [.9, 3.1])
        self.assertEqual(plot.zoom.snapshot()["requested"], [1., 1.])
        for denial in (self.canvas.curve_zoom_snapshot(other),
                       self.canvas.set_curve_zoom_ratio(other, 1., 5.), self.canvas.reset_curve_zoom(other)):
            self.assertEqual(denial["code"], "not_authorized")

    def test_close_reopen_unload_and_reactivate_ignore_old_callbacks(self):
        view = self.open(mode="full")
        plot = self.plugin.custom.views[view]
        old_callback = plot.listener
        page_id = self.ws.active_page().page_id
        self.edit(4)
        self.assertTrue(self.ws.close_view(view).ok)
        process_events(self.app)
        self.assertIsNone(plot.listener)
        self.assertEqual(plot.disposed, 1)
        self.assertFalse(self.tool.panel.isVisible())
        self.assertNotIn(view, self.tool._panel_open_by_view)
        reopened = self.ws.open_page_in_new_view(page_id).view_id
        process_events(self.app)
        current = self.plugin.custom.views[reopened]
        self.assertEqual(current.zoom.snapshot()["requested"], [1., 1.])
        callback = current.listener
        self.assertTrue(self.runtime.deactivate_plugin("labzoom"))
        process_events(self.app)
        self.assertIsNone(current.listener)
        self.assertEqual(current.disposed, 1)
        replacement = _Plugin()
        self.runtime.activate_plugin_object(replacement, plugin_id="labzoom")
        process_events(self.app)
        new_view = replacement.workspace.active_view().view_id
        new_plot = replacement.custom.views[new_view]
        self.edit(2)
        self.tool.panel.edit.setText("3")
        for stale in (old_callback, callback):
            stale({"available": True, "requested": [1., 99.]})
        self.assertEqual(self.tool.panel.edit.text(), "3")
        self.assertEqual(new_plot.zoom.snapshot()["requested"], [1., 2.])

    def test_host_curve_reopens_with_matching_limits_request_and_first_wheel(self):
        view = self.open("labzoom:1d")
        page_id = self.ws.active_page().page_id
        state = self.plugin.canvas
        facade = self.runtime.services.lookup("builtin.canvas.state")
        self.edit(4)
        saved, limits = facade.export_view_state(view), self.limits(view)
        self.assertTrue(self.ws.close_view(view).ok)
        view = self.ws.open_page_in_new_view(page_id).view_id
        process_events(self.app)
        self.assertTrue(facade.restore_view_state(view, saved))
        self.assertTrue(facade.restore_view_limits(view, limits))
        self.assertEqual(self.tool.panel.edit.text(), "4.00")
        host = self.runtime.services.lookup(CORE_CANVAS)._views[view].surface
        self.assertEqual(host.curve_zoom_snapshot()["effective"], [1., 4.])
        px, py = host.ax.transAxes.transform((.5, .5))
        event = MouseEvent("scroll_event", host.canvas, px, py, step=1, button="up")
        host.canvas.callbacks.process(event.name, event)
        self.assertEqual(host.curve_zoom_snapshot()["effective"], [1.25, 5.])
        self.assertAlmostEqual(np.ptp(state.viewport_snapshot(view)["limits"]["ylim"]), .66)
        self.reset.click()
        reset_state = facade.export_view_state(view)
        self.edit(.5)
        self.assertTrue(facade.restore_view_state(view, reset_state))
        self.assertEqual(host.curve_zoom_snapshot()["requested"], [1., 4.])
        self.assertEqual(host.curve_zoom_snapshot()["effective"], [1., 1.])
        # 旧配方只保存轴限，恢复偏心窗口后无效输入不能破坏当前视窗。
        self.assertTrue(facade.restore_view_limits(view, {"xlim": [0., 2.2]}))
        self.assertEqual(host.curve_zoom_snapshot()["effective"], [2., 1.])
        before = self.limits(view)
        self.assertFalse(facade.restore_view_limits(view, {"ylim": [0., 0.]}))
        self.assertEqual(self.limits(view), before)

    def test_generic_and_external_waterfall_follow_the_same_toolbar(self):
        activate_plugin_dir(self.runtime, REPO_ROOT / "plugins" / "edc_waterfall")
        generic = self.open("builtin:generic_curve", base_curve={"x_data": X.tolist(), "y_data": Y.tolist()})
        self.edit(4)
        np.testing.assert_allclose(self.limits(generic)["ylim"], [.0875, .9125])
        curves = [[1., 0.], [.2, 1.]]
        waterfall = self.open("edc_waterfall:waterfall", k=[0., 1.], energy=[-1., 1.],
                              curves=curves, raw_curves=curves)
        original = self.limits(waterfall)
        self.edit(4)
        self.assertAlmostEqual(np.ptp(self.limits(waterfall)["ylim"]), np.ptp(original["ylim"]) / 4)
        self.reset.click()
        self.assertEqual(self.limits(waterfall), original)
        self.assertTrue(self.ws.activate_view(generic).ok)
        np.testing.assert_allclose(self.limits(generic)["ylim"], [.0875, .9125])
