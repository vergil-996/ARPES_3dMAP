# -*- coding: utf-8 -*-
"""Phase 6 flow 4: control drag -> refresh pipeline, layouts, stale gating and switching."""
from __future__ import annotations

import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.contracts.services import (
    CORE_CANVAS,
    CORE_DATA,
    CORE_EXPORT,
    CORE_SHELL,
    CORE_WORKSPACE,
    EVENT_WORKSPACE_PAGE_UPDATED,
)
from tests.integration._parity_flow_support import (
    boot_flow_runtime,
    ensure_app,
    load_source_via_command,
    make_home,
    max_abs_diff,
    page_view,
    process_events,
    show_window,
    synthetic_4d,
    wait_until,
    wait_view_snapshot,
)


class Flow4RefreshTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-flow4-")
        self.tmp_root = Path(self._tmp.name)
        self.runtime = None

    def tearDown(self):
        if self.runtime is not None:
            try:
                self.runtime.shutdown()
            except Exception:
                pass
            self.runtime = None
        process_events(self.app, rounds=5)
        self._tmp.cleanup()

    def boot(self):
        runtime, receipt = boot_flow_runtime(self.tmp_root)
        self.runtime = runtime
        self.assertTrue(receipt.ok, receipt.to_dict())
        window = show_window(runtime)
        shell = runtime.services.lookup(CORE_SHELL)
        workspace = runtime.services.lookup(CORE_WORKSPACE)
        data = runtime.services.lookup(CORE_DATA)
        canvas = runtime.services.lookup(CORE_CANVAS)
        export = runtime.services.lookup(CORE_EXPORT)
        return window, shell, workspace, data, canvas, export

    @staticmethod
    def _levels_of(snapshot):
        if snapshot is None:
            return ()
        style = snapshot.metadata.get("display_style") if isinstance(snapshot.metadata, dict) else None
        if isinstance(style, dict) and "levels" in style:
            return tuple(float(v) for v in style["levels"])
        return ()

    def _wait_levels(self, canvas, page_id, levels, *, timeout=8.0):
        def ready():
            snapshot = wait_view_snapshot(canvas, page_id, timeout=0.1, app=self.app)[0]
            return snapshot is not None and self._levels_of(snapshot) == tuple(levels)

        return wait_until(ready, timeout=timeout, app=self.app)

    # ------------------------------------------------------------------ 4a
    def test_display_only_drag_coalescing_release_export_and_page_write_recompute(self):
        window, shell, workspace, data, canvas, export = self.boot()
        fixture = synthetic_4d(self.tmp_root / "flow4_4d.npz")
        source_id = load_source_via_command(self.runtime, fixture["path"], display_name="合成 4D")
        home = workspace.active_page()
        view = page_view(workspace, home.page_id)
        self.assertIsNotNone(view)
        snapshot = wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)[0]
        self.assertIsNotNone(snapshot)
        state = self.runtime.services.lookup("builtin.display_controls.state")

        # continuous levels drag with pauses and reversals, then release + immediate export
        canvas.reset_refresh_metrics()
        drag_values = [
            (10.0, 40.0, 90.0),
            (20.0, 50.0, 80.0),
            (5.0, 60.0, 95.0),
            (15.0, 45.0, 85.0),
            (12.0, 35.0, 75.0),
        ]
        for index, (low, gray, high) in enumerate(drag_values):
            state.set_levels(
                home.page_id, low, gray, high,
                quality="preview", cause="levels_drag", display_only=True,
            )
            if index == 2:
                process_events(self.app, rounds=1)
                time.sleep(0.02)
        self.assertTrue(
            wait_until(
                lambda: canvas.refresh_metrics().get("preview_renders", 0) >= 1,
                timeout=4.0,
                app=self.app,
            )
        )
        mid = canvas.refresh_metrics()
        self.assertGreaterEqual(mid["preview_renders"], 1, mid)
        self.assertGreaterEqual(mid["coalesced_previews"], 1, mid)
        self.assertEqual(mid["captures"], 0, mid)
        self.assertGreaterEqual(mid["display_only_renders"], 1, mid)
        final_levels = (18.0, 48.0, 88.0)
        state.set_levels(
            home.page_id, *final_levels,
            quality="exact", cause="levels_commit", display_only=True,
        )
        # release then immediate export: publication snapshot sees final parameters at once
        captured = export.capture_publication_snapshot(home.page_id)
        self.assertEqual(tuple(float(v) for v in captured.levels_params), final_levels)
        self.assertTrue(self._wait_levels(canvas, home.page_id, final_levels))
        metrics = canvas.refresh_metrics()
        self.assertEqual(metrics["captures"], 0, metrics)
        self.assertGreaterEqual(metrics["exact_renders"], 1, metrics)
        self.assertGreaterEqual(metrics["display_only_renders"], 1, metrics)
        page_params = workspace.get_page(home.page_id).provenance["params"]
        self.assertEqual(tuple(page_params["display_style"]["levels"]), final_levels)

        # opacity curve drag: previews coalesce, final release lands once
        canvas.reset_refresh_metrics()
        point_drags = [
            [[0.0, 0.0], [0.5, 0.2], [1.0, 1.0]],
            [[0.0, 0.0], [0.4, 0.3], [1.0, 1.0]],
            [[0.0, 0.15], [0.5, 0.5], [1.0, 0.9]],
            [[0.0, 0.0], [0.6, 0.35], [1.0, 1.0]],
        ]
        for points in point_drags:
            state.set_opacity_points(
                home.page_id, points, interpolation="linear",
                quality="preview", cause="opacity_drag", display_only=True,
            )
            process_events(self.app, rounds=1)
        final_points = [[0.0, 0.0], [0.25, 0.15], [0.75, 0.8], [1.0, 1.0]]
        state.set_opacity_points(
            home.page_id, final_points, interpolation="linear",
            quality="exact", cause="opacity_commit", display_only=True,
        )
        self.assertTrue(
            wait_until(
                lambda: (
                    wait_view_snapshot(canvas, home.page_id, timeout=0.1, app=self.app)[0]
                    .metadata.get("display_style", {})
                    .get("opacity", {})
                    .get("points")
                    == final_points
                ),
                timeout=8.0,
                app=self.app,
            )
        )
        opacity_metrics = canvas.refresh_metrics()
        self.assertEqual(opacity_metrics["captures"], 0, opacity_metrics)
        self.assertGreaterEqual(opacity_metrics["coalesced_previews"], 1, opacity_metrics)
        self.assertGreaterEqual(opacity_metrics["exact_renders"], 1, opacity_metrics)

        # ordinary page write (frame change) -> event -> recompute -> canvas submission
        canvas.reset_refresh_metrics()
        events = []
        subscription = self.runtime.events.subscribe(
            EVENT_WORKSPACE_PAGE_UPDATED, lambda payload: events.append(dict(payload))
        )
        try:
            updated = workspace.update_page_params(home.page_id, {"frame_index": 1})
            self.assertTrue(updated.ok, updated.message)
            self.assertTrue(
                wait_until(
                    lambda: (
                        wait_view_snapshot(canvas, home.page_id, timeout=0.1, app=self.app)[0]
                        is not None
                        and wait_view_snapshot(canvas, home.page_id, timeout=0.1, app=self.app)[0]
                        .metadata.get("frame_index")
                        == 1
                    ),
                    timeout=10.0,
                    app=self.app,
                )
            )
        finally:
            subscription.release()
        self.assertTrue(any(str(item.get("page_id")) == home.page_id for item in events), events)
        submitted = wait_view_snapshot(canvas, home.page_id, app=self.app)[0]
        self.assertLessEqual(max_abs_diff(submitted.array, fixture["data"][..., 1]), 1e-6)
        changed = canvas.refresh_metrics()
        self.assertGreaterEqual(changed["captures"], 1, changed)
        self.assertGreaterEqual(changed["renders"], 1, changed)
        self.assertGreaterEqual(changed["exact_renders"], 1, changed)
        # real card and view grid reflect the active page/state
        card = None
        from PyQt5.QtWidgets import QApplication

        for widget in QApplication.allWidgets():
            try:
                if widget.objectName() == "display_card_levels":
                    card = widget
                    break
            except RuntimeError:
                continue
        if card is not None:
            self.assertEqual(str(card._page_id), home.page_id)
            self.assertEqual(
                tuple(float(v) for v in card._service.display_style(home.page_id)["levels"]),
                final_levels,
            )
        self.assertEqual(window.status_page_label.text(), home.title)

    # ------------------------------------------------------------------ 4b
    def test_global_colormap_on_first_render_and_reopen(self):
        _, _, workspace, _, canvas, _ = self.boot()
        fixture = synthetic_4d(self.tmp_root / "colormap.npz")
        load_source_via_command(self.runtime, fixture["path"], display_name="色带")
        home = workspace.active_page()
        wait_view_snapshot(canvas, home.page_id, app=self.app)
        state = self.runtime.services.lookup("builtin.display_controls.state")
        state.set_colormap_for_all_views("plasma", page_id=home.page_id)
        slicing = self.runtime.active_instance("builtin.slicing").plugin.runtime
        receipt = slicing.create_axis_slice((2,), source_page=home)[0]
        self.assertTrue(receipt.ok, receipt.message)
        snapshot, *_ = wait_view_snapshot(canvas, receipt.page_id, app=self.app)
        self.assertEqual(snapshot.metadata["colormap"], "plasma")
        self.assertEqual(state.colormap(receipt.page_id), "plasma")

        self.assertTrue(workspace.close_view(page_view(workspace, home.page_id).view_id).ok)
        state.set_colormap_for_all_views("viridis", page_id=receipt.page_id)
        self.assertTrue(workspace.open_page_in_new_view(home.page_id, activate=False).ok)
        self.assertEqual(workspace.get_page(home.page_id).provenance["params"]["colormap"], "viridis")
        snapshot, *_ = wait_view_snapshot(canvas, home.page_id, app=self.app)
        self.assertEqual(snapshot.metadata["colormap"], "viridis")

    def test_empty_single_2d_single_3d_multiview_refresh_paths_and_stale_gate(self):
        window, shell, workspace, data, canvas, export = self.boot()
        # empty window
        self.assertEqual(len(workspace.list_views()), 0)
        self.assertEqual(len(workspace.list_pages()), 0)
        self.assertEqual(tuple(canvas.attached_views()), ())
        canvas.reset_refresh_metrics()
        canvas.request_refresh("missing-view", cause="probe", quality="exact")
        empty_metrics = canvas.refresh_metrics()
        self.assertEqual(empty_metrics["dropped_closed"], 1, empty_metrics)
        self.assertEqual(empty_metrics["renders"], 0, empty_metrics)

        # single 3D view
        fixture = synthetic_4d(self.tmp_root / "layout_4d.npz")
        source_id = load_source_via_command(self.runtime, fixture["path"], display_name="布局源")
        home = workspace.active_page()
        home_view = page_view(workspace, home.page_id)
        self.assertIsNotNone(home_view)
        self.assertEqual(len(workspace.list_views()), 1)
        wait_view_snapshot(canvas, home.page_id, timeout=15.0, app=self.app)
        state = self.runtime.services.lookup("builtin.display_controls.state")
        canvas.reset_refresh_metrics()
        state.set_levels(home.page_id, 15.0, 45.0, 85.0, quality="exact",
                         cause="levels", display_only=True)
        self.assertTrue(self._wait_levels(canvas, home.page_id, (15.0, 45.0, 85.0)))
        three_d_metrics = canvas.refresh_metrics()
        self.assertEqual(three_d_metrics["captures"], 0, three_d_metrics)
        self.assertGreaterEqual(three_d_metrics["renders"], 1, three_d_metrics)
        canvas.reset_refresh_metrics()
        workspace.update_page_params(home.page_id, {"frame_index": 2})
        self.assertTrue(
            wait_until(
                lambda: (
                    wait_view_snapshot(canvas, home.page_id, timeout=0.1, app=self.app)[0]
                    is not None
                    and wait_view_snapshot(canvas, home.page_id, timeout=0.1, app=self.app)[0]
                    .metadata.get("frame_index")
                    == 2
                ),
                timeout=10.0,
                app=self.app,
            )
        )
        changed = canvas.refresh_metrics()
        self.assertGreaterEqual(changed["captures"], 1, changed)
        np.testing.assert_allclose(
            wait_view_snapshot(canvas, home.page_id, app=self.app)[0].array,
            fixture["data"][..., 2],
            atol=1e-6,
        )

        # back to frame 0, then single 2D slice view
        workspace.update_page_params(home.page_id, {"frame_index": 0})
        wait_until(
            lambda: wait_view_snapshot(canvas, home.page_id, timeout=0.1, app=self.app)[0]
            .metadata.get("frame_index") == 0,
            timeout=10.0,
            app=self.app,
        )
        slicing = self.runtime.active_instance("builtin.slicing").plugin.runtime
        slice_receipt = slicing.create_axis_slice((2,), source_page=home)[0]
        self.assertTrue(slice_receipt.ok, slice_receipt.message)
        slice_page = workspace.get_page(slice_receipt.page_id)
        wait_view_snapshot(canvas, slice_page.page_id, timeout=10.0, app=self.app)
        self.assertTrue(workspace.close_view(home_view.view_id).ok)
        process_events(self.app, rounds=3)
        self.assertEqual(len(workspace.list_views()), 1)
        self.assertEqual(workspace.active_page().page_id, slice_page.page_id)
        slice_view = page_view(workspace, slice_page.page_id)
        self.assertIsNotNone(slice_view)
        canvas.reset_refresh_metrics()
        state.set_colormap(slice_page.page_id, "viridis", quality="exact",
                           cause="colormap", display_only=True)
        self.assertTrue(
            wait_until(
                lambda: (
                    wait_view_snapshot(canvas, slice_page.page_id, timeout=0.1, app=self.app)[0]
                    .metadata.get("colormap")
                    == "viridis"
                ),
                timeout=8.0,
                app=self.app,
            )
        )
        colormap_metrics = canvas.refresh_metrics()
        self.assertEqual(colormap_metrics["captures"], 0, colormap_metrics)
        self.assertGreaterEqual(colormap_metrics["renders"], 1, colormap_metrics)
        canvas.reset_refresh_metrics()
        workspace.update_page_params(slice_page.page_id, {"low": 0, "up": 0})
        expected_slice = fixture["data"][:, :, 0, 0].T
        self.assertTrue(
            wait_until(
                lambda: max_abs_diff(
                    wait_view_snapshot(canvas, slice_page.page_id, timeout=0.1, app=self.app)[0].array,
                    expected_slice,
                )
                < 1e-4,
                timeout=10.0,
                app=self.app,
            )
        )
        refreshed = canvas.refresh_metrics()
        self.assertGreaterEqual(refreshed["captures"], 1, refreshed)
        self.assertGreaterEqual(refreshed["renders"], 1, refreshed)

        # multi-view: refreshing the focused 2D page does not touch the other 3D page
        opened = workspace.open_page_in_new_view(home.page_id, activate=True)
        self.assertTrue(opened.ok, opened.message)
        process_events(self.app, rounds=3)
        self.assertEqual(len(workspace.list_views()), 2)
        home_view_new = page_view(workspace, home.page_id)
        before_home = wait_view_snapshot(canvas, home.page_id, timeout=5.0, app=self.app)[0]
        home_levels_before = self._levels_of(before_home)
        canvas.reset_refresh_metrics()
        state.set_levels(slice_page.page_id, 5.0, 25.0, 95.0, quality="exact",
                         cause="levels", display_only=True)
        self.assertTrue(self._wait_levels(canvas, slice_page.page_id, (5.0, 25.0, 95.0)))
        multi_metrics = canvas.refresh_metrics()
        self.assertEqual(multi_metrics["captures"], 0, multi_metrics)
        self.assertGreaterEqual(multi_metrics["exact_renders"], 1, multi_metrics)
        after_home = wait_view_snapshot(canvas, home.page_id, timeout=2.0, app=self.app)[0]
        self.assertEqual(self._levels_of(after_home), home_levels_before)

        # stale page id against another page's view is dropped before any render
        canvas.reset_refresh_metrics()
        before_slice = wait_view_snapshot(canvas, slice_page.page_id, app=self.app)[0]
        canvas.request_refresh(
            slice_view.view_id, cause="probe", quality="exact", page_id=home.page_id
        )
        stale_metrics = canvas.refresh_metrics()
        self.assertGreaterEqual(stale_metrics["dropped_stale"], 1, stale_metrics)
        self.assertEqual(stale_metrics["renders"], 0, stale_metrics)
        after_slice = wait_view_snapshot(canvas, slice_page.page_id, app=self.app)[0]
        np.testing.assert_array_equal(after_slice.array, before_slice.array)

    # ------------------------------------------------------------------ 4c
    def test_fast_source_switch_cancelled_preview_close_reopen_and_old_error_gating(self):
        window, shell, workspace, data, canvas, export = self.boot()
        fixture_a = synthetic_4d(self.tmp_root / "switch_a.npz", shape=(4, 3, 5, 4))
        fixture_b = synthetic_4d(self.tmp_root / "switch_b.npz", shape=(3, 2, 4, 3))
        source_a = load_source_via_command(self.runtime, fixture_a["path"], display_name="源A",
                                           auto_open=False)
        home_a = make_home(workspace, source_a, params={"frame_index": 0}, title="主页A",
                           open_view=True, activate=True)
        source_b = load_source_via_command(self.runtime, fixture_b["path"], display_name="源B",
                                           auto_open=False)
        home_b = make_home(workspace, source_b, params={"frame_index": 0}, title="主页B",
                           open_view=True, activate=True)
        view_a = page_view(workspace, home_a.page_id)
        view_b = page_view(workspace, home_b.page_id)
        self.assertNotEqual(view_a.view_id, view_b.view_id)
        wait_view_snapshot(canvas, home_a.page_id, timeout=15.0, app=self.app)
        wait_view_snapshot(canvas, home_b.page_id, timeout=15.0, app=self.app)
        state = self.runtime.services.lookup("builtin.display_controls.state")
        state.set_levels(home_a.page_id, 10.0, 40.0, 90.0, quality="exact", display_only=True)
        state.set_levels(home_b.page_id, 0.0, 30.0, 60.0, quality="exact", display_only=True)
        self.assertTrue(self._wait_levels(canvas, home_a.page_id, (10.0, 40.0, 90.0)))
        self.assertTrue(self._wait_levels(canvas, home_b.page_id, (0.0, 30.0, 60.0)))

        # fast source switching keeps per-page state and does not cross-overwrite
        canvas.reset_refresh_metrics()
        workspace.switch_source(source_a)
        process_events(self.app, rounds=1)
        state.set_levels(home_a.page_id, 22.0, 52.0, 82.0, quality="preview",
                         cause="levels_drag", display_only=True)
        workspace.switch_source(source_b)
        process_events(self.app, rounds=1)
        workspace.switch_source(source_a)
        process_events(self.app, rounds=1)
        workspace.switch_source(source_b)
        self.assertTrue(
            wait_until(
                lambda: workspace.active_source_id() == source_b
                and workspace.active_page().page_id == home_b.page_id,
                timeout=5.0,
                app=self.app,
            )
        )
        b_snapshot = wait_view_snapshot(canvas, home_b.page_id, app=self.app)[0]
        self.assertEqual(self._levels_of(b_snapshot), (0.0, 30.0, 60.0))
        self.assertTrue(
            wait_until(
                lambda: self._levels_of(
                    wait_view_snapshot(canvas, home_a.page_id, timeout=0.1, app=self.app)[0]
                )
                == (22.0, 52.0, 82.0),
                timeout=8.0,
                app=self.app,
            )
        )
        self.assertEqual(
            tuple(workspace.get_page(home_b.page_id).provenance["params"]["display_style"]["levels"]),
            (0.0, 30.0, 60.0),
        )
        self.assertEqual(
            tuple(workspace.get_page(home_a.page_id).provenance["params"]["display_style"]["levels"]),
            (22.0, 52.0, 82.0),
        )

        # cancelled pending preview: close the view before dispatch; no stale result, no old error
        canvas.reset_refresh_metrics()
        state.set_levels(home_a.page_id, 33.0, 63.0, 83.0, quality="preview",
                         cause="levels_drag", display_only=True)
        self.assertTrue(workspace.close_view(view_a.view_id).ok)
        process_events(self.app, rounds=2)
        time.sleep(0.15)
        process_events(self.app, rounds=3)
        close_metrics = canvas.refresh_metrics()
        self.assertGreaterEqual(
            close_metrics["dropped_closed"] + close_metrics["dropped_stale"], 1, close_metrics
        )
        self.assertIsNone(canvas._views.get(view_a.view_id))
        b_after = wait_view_snapshot(canvas, home_b.page_id, timeout=2.0, app=self.app)[0]
        self.assertEqual(self._levels_of(b_after), (0.0, 30.0, 60.0))
        self.assertIsNone(canvas._views[view_b.view_id].render_error)

        # close and reopen the page: final params are rendered from scratch, no stale state
        reopened = workspace.open_page_in_new_view(home_a.page_id, activate=True)
        self.assertTrue(reopened.ok, reopened.message)
        self.assertTrue(reopened.view_opened)
        new_view_id = reopened.view_id
        self.assertTrue(
            wait_until(
                lambda: self._levels_of(
                    wait_view_snapshot(canvas, home_a.page_id, timeout=0.1, app=self.app)[0]
                )
                == (33.0, 63.0, 83.0),
                timeout=10.0,
                app=self.app,
            )
        )
        self.assertIsNone(canvas._views[new_view_id].render_error)
        self.assertEqual(workspace.active_page().page_id, home_a.page_id)

        # stale page id while a different page is mounted is discarded before compute
        canvas.reset_refresh_metrics()
        wrapper_calls = []
        original_capture = data.capture_view_data

        def unexpected_capture(*args, **kwargs):
            wrapper_calls.append((args, kwargs))
            return original_capture(*args, **kwargs)

        data.capture_view_data = unexpected_capture
        try:
            canvas.request_refresh(
                new_view_id, cause="probe", quality="exact", page_id=home_b.page_id
            )
            process_events(self.app, rounds=4)
        finally:
            data.capture_view_data = original_capture
        stale_metrics = canvas.refresh_metrics()
        self.assertGreaterEqual(stale_metrics["dropped_stale"], 1, stale_metrics)
        self.assertEqual(stale_metrics["renders"], 0, stale_metrics)
        self.assertEqual(wrapper_calls, [])
        self.assertIsNone(canvas._views[new_view_id].render_error)
        self.assertEqual(
            self._levels_of(wait_view_snapshot(canvas, home_a.page_id, app=self.app)[0]),
            (33.0, 63.0, 83.0),
        )
        # rapid source switch again leaves both views healthy
        for _ in range(4):
            workspace.switch_source(source_b)
            workspace.switch_source(source_a)
        process_events(self.app, rounds=3)
        self.assertTrue(
            wait_until(
                lambda: workspace.active_source_id() == source_a
                and workspace.active_page().page_id == home_a.page_id,
                timeout=5.0,
                app=self.app,
            )
        )
        self.assertEqual(
            self._levels_of(wait_view_snapshot(canvas, home_a.page_id, app=self.app)[0]),
            (33.0, 63.0, 83.0),
        )
        self.assertEqual(
            self._levels_of(wait_view_snapshot(canvas, home_b.page_id, app=self.app)[0]),
            (0.0, 30.0, 60.0),
        )
        self.assertIsNone(canvas._views[new_view_id].render_error)
        self.assertIsNone(canvas._views[view_b.view_id].render_error)


if __name__ == "__main__":
    unittest.main()
