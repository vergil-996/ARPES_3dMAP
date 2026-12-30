"""合成二维页面经真实工作区、网格与 Qt 画布显示，覆盖扩容、换绑和回收。"""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

import numpy as np
from PyQt5 import sip

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_CANVAS, CORE_SHELL, CORE_WORKSPACE, EXT_PAGE_TYPES
from bandscope.rendering.refresh_pipeline import ComputeResult
from tests.plugins._official_support import boot_runtime, ensure_app, process_events


class _Maps:
    page_kind = "gridprobe:map"
    surface_kind = "2d"
    display_name = "格子"
    requires_source = False
    can_duplicate = True
    export_formats = ()

    def create_initial_params(self, init_args, ctx):
        return dict(init_args["params"])

    def compute_render_model(self, page, data, cancel):
        params = page.provenance["params"]
        if params.get("fail"):
            raise ValueError("synthetic first frame failure")
        return DataSnapshot(
            scope=DataScope.DISPLAYED_CURRENT, kind=DataKind.MAP_2D,
            source_id="", page_id=page.page_id, data_generation=1,
            array=np.arange(30.).reshape(5, 6) + params["number"] * 100,
            axes=(AxisSpec("X", "x", "", np.arange(6.), True, True),
                  AxisSpec("Y", "y", "", np.arange(5.), True, True)),
            metadata={"array_axis_order": (1, 0)},
        )

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        return None

    def serialize_page(self, page):
        return dict(page.provenance["params"])

    def deserialize_page(self, payload, schema_version):
        return dict(payload)


class _Plugin(BandScopePlugin):
    def activate(self, ctx):
        self.workspace = ctx.get_service(CORE_WORKSPACE)
        ctx.contribute(EXT_PAGE_TYPES, _Maps())

    def deactivate(self):
        pass


class DynamicGridTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="grid-runtime-")
        self.addCleanup(tmp.cleanup)
        runtime, receipt = boot_runtime(Path(tmp.name))
        self.addCleanup(process_events, self.app)
        self.addCleanup(runtime.shutdown)
        self.assertTrue(receipt.ok, receipt.to_dict())
        plugin = _Plugin()
        runtime.activate_plugin_object(plugin, plugin_id="gridprobe")
        self.ws = plugin.workspace
        self.canvas = runtime.services.lookup(CORE_CANVAS)
        window = runtime.services.lookup(CORE_SHELL).ensure_window()
        window.resize(1500, 950)
        window.show()
        process_events(self.app)
        self.grid = runtime.services.lookup(CORE_WORKSPACE)._view_grid

    def create(self, number, *, show=True):
        receipt = self.ws.create_page(
            _Maps.page_kind, title=f"图 {number}", params={"number": number},
            open_view=show, activate=number == 1,
        )
        self.assertTrue(receipt.ok, receipt)
        if show:
            self.assertTrue(receipt.view_opened)
            self.assertEqual(self.canvas.capture_view_snapshot(receipt.view_id).page_id, receipt.page_id)
        return receipt

    def assert_focus(self, vid):
        self.assertEqual(self.ws.active_view().view_id, vid)
        self.assertEqual(self.canvas.focused_view_id(), vid)
        self.assertEqual(self.grid.active_view_id, vid)

    def assert_visible_map(self, vid, number):
        view = self.canvas._views[vid]
        self.assertTrue(view.host.isVisible())
        self.assertTrue(view.surface.canvas.isVisible())
        self.assertTrue(self.grid.body_rect(vid).contains(view.host.geometry()))
        expected = np.arange(30.).reshape(5, 6) + number * 100
        np.testing.assert_array_equal(self.canvas.capture_view_snapshot(vid).array, expected)
        np.testing.assert_array_equal(view.surface.ax.images[0].get_array(), expected)
        self.assertFalse(view.surface.canvas.grab().isNull())

    def preview(self, vid):
        self.canvas.refresh_coordinator(vid).preview_interval_ms = 60000
        self.canvas.request_refresh(vid, cause="levels_drag", quality="preview")
        return self.canvas._pending_previews[vid]

    def test_thirteen_live_surfaces_zoom_restore_and_release(self):
        ids = [self.create(i).view_id for i in range(1, 7)]
        empty = self.ws.open_empty_view(activate=False)
        self.assertTrue(empty.ok, empty)
        seventh = empty.view_id
        process_events(self.app)
        self.assertTrue(self.grid._surfaces[seventh].isVisible())
        self.assertIsNone(self.canvas.capture_view_snapshot(seventh))
        self.assert_focus(ids[0])
        page = self.create(7, show=False)
        bound = self.ws.attach_page_to_view(seventh, page.page_id, activate=False)
        self.assertTrue(bound.ok, bound)
        ids.append(seventh)
        for total in (7, 9, 12, 13):
            ids.extend(self.create(i).view_id for i in range(len(ids) + 1, total + 1))
            process_events(self.app)
            self.assertEqual(self.grid.visible_view_ids(), ids)
            self.assert_focus(ids[0])
            for i, vid in enumerate(ids):
                body = self.grid.body_rect(vid)
                self.assertTrue(body.isValid())
                self.assertFalse(any(body.intersects(self.grid.body_rect(v)) for v in ids[:i]))
                self.assert_visible_map(vid, i + 1)

        self.assertTrue(self.ws.set_view_zoomed(seventh, True).ok)
        process_events(self.app)
        self.assert_focus(ids[0])
        self.assertEqual(self.grid.visible_view_ids(), [seventh])
        self.assert_visible_map(seventh, 7)
        self.assertFalse(self.canvas._views[ids[-1]].host.isVisible())
        self.assertTrue(self.ws.activate_view(seventh).ok)
        self.assert_focus(seventh)
        self.assertTrue(self.ws.set_view_zoomed(seventh, False).ok)
        process_events(self.app)
        self.assertEqual(self.grid.visible_view_ids(), ids)
        self.assert_visible_map(ids[-1], 13)

        self.assertTrue(self.ws.activate_view(ids[-1]).ok)
        view = self.canvas._views[seventh]
        released = (view.host, view.surface.canvas, self.canvas.refresh_coordinator(seventh))
        request, ctx = self.preview(seventh)
        self.assertTrue(self.ws.close_view(seventh).ok)
        process_events(self.app)
        self.canvas._dispatch_refresh_request(seventh, request)
        self.canvas._present_volume_preview(request, ComputeResult(value=None, metadata={"context": ctx}))
        self.assert_focus(ids[-1])
        self.assertEqual(self.grid.visible_view_ids(), [v for v in ids if v != seventh])
        self.assertTrue(all(sip.isdeleted(widget) for widget in released))
        self.assertIsNone(self.canvas.capture_view_snapshot(seventh))
        self.assertIsNone(self.canvas.refresh_coordinator(seventh))
        for table in (self.canvas._views, self.canvas._view_display_cache, self.canvas._pending_previews,
                      self.canvas._view_request_tokens, self.canvas._view_axes_state,
                      self.grid._surfaces, self.grid._headers, self.grid._snapshots, self.grid._pixmaps):
            self.assertNotIn(seventh, table)
        self.assertNotIn(id(view.host), self.grid._frames)
        self.assertFalse(any(vid == seventh for vid, _ in self.canvas._refresh_contexts))
        self.assert_visible_map(ids[-1], 13)

    def test_first_frame_failure_and_late_refresh_after_rebinding(self):
        ids = [self.create(i).view_id for i in range(1, 7)]
        failed = self.ws.create_page(
            _Maps.page_kind, params={"fail": True}, open_view=True, activate=True,
        )
        self.assertFalse(failed.ok)
        self.assertEqual(failed.code, ErrorCode.SURFACE_UNAVAILABLE.value)
        self.assertTrue(failed.page_registered)
        self.assertFalse(failed.view_opened)
        process_events(self.app)
        self.assertEqual(self.grid.visible_view_ids(), ids)
        self.assertEqual(set(self.canvas._views), set(ids))
        self.assert_focus(ids[0])

        seventh = self.create(7).view_id
        rejected = self.ws.attach_page_to_view(seventh, failed.page_id, activate=True)
        self.assertFalse(rejected.ok)
        self.assertEqual(rejected.code, ErrorCode.SURFACE_UNAVAILABLE.value)
        process_events(self.app)
        self.assert_focus(ids[0])
        self.assert_visible_map(seventh, 7)

        page = self.create(8, show=False)
        old, old_ctx = self.preview(seventh)
        self.assertTrue(self.ws.attach_page_to_view(seventh, page.page_id, activate=False).ok)
        current, ctx = self.preview(seventh)
        self.assertEqual(current.generation, old.generation)
        self.canvas._dispatch_refresh_request(seventh, old)
        self.canvas._present_volume_preview(old, ComputeResult(value=None, metadata={"context": old_ctx}))
        self.assertIs(self.canvas._refresh_contexts[(seventh, current.generation)], ctx)
        self.assertIs(self.canvas._pending_previews[seventh][0], current)
        self.canvas._dispatch_refresh_request(seventh, current)
        self.assertNotIn(seventh, self.canvas._pending_previews)
        process_events(self.app)
        self.assert_focus(ids[0])
        self.assert_visible_map(seventh, 8)
