# -*- coding: utf-8 -*-
"""三态显示平滑视效（关闭 / 柔和 / 平滑）跨层测试。"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from PyQt5.QtWidgets import QApplication

import bandscope.ui.theme as theme
from bandscope.builtin.canvas.surfaces import draw_map_image, draw_map_rgba
from bandscope.builtin.canvas.geometry2d import Map2DTransform
from bandscope.builtin.display_controls.entry import (
    STATE_SERVICE_ID,
    DisplayControlsPlugin,
    build_slot_contributions,
)
from bandscope.builtin.display_controls.widgets import ToolbarSmoothingButton
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_WORKSPACE
from bandscope.contracts.ui import WorkspaceContext
from bandscope.core.display_style import (
    DISPLAY_SMOOTHING_KEY,
    SMOOTHING_OFF,
    SMOOTHING_SMOOTH,
    SMOOTHING_SOFT,
    effective_volume_quality,
    legacy_render_quality,
    new_render_quality,
    next_display_smoothing,
    normalize_display_smoothing,
    resolved_render_quality,
    smoothing_2d_params,
)
from bandscope.exporting.publication_models import (
    OutputOptions,
    PublicationSnapshot,
    resolve_style,
)
from bandscope.exporting.publication_renderers import render_2d, render_path_slice_publication
from bandscope.rendering.path_slice import stitch_path_segments_rgba
from bandscope.rendering.render_core import (
    VisualEngine,
    VolumeRenderSession,
    configure_volume_quality,
)
from bandscope.ui.vector_icons import vector_icon
from tests.builtin.test_display_controls_support import (
    ensure_app,
    make_harness_kernel,
    process_events,
)
from tests.support.environment import requires_opengl


def _ensure_qapp():
    return ensure_app()


class _FakeWorkspace:
    def __init__(self):
        self.pages = {}
        self.views = {}
        self.updates = []
        self.active_view_id = ""
        self.active_page_id = ""

    def health_check(self):
        return True

    def add_page(self, page_id, page_kind="builtin:home", params=None):
        self.pages[page_id] = SimpleNamespace(
            page_id=page_id,
            source_id="src1",
            page_kind=page_kind,
            title=page_id,
            provenance={"params": dict(params or {})},
        )

    def add_view(self, view_id, page_id):
        self.views[view_id] = SimpleNamespace(view_id=view_id, page_id=page_id, is_zoomed=False)
        if not self.active_view_id:
            self.active_view_id = view_id
            self.active_page_id = page_id

    def set_active(self, view_id, page_id):
        self.active_view_id = view_id
        self.active_page_id = page_id

    def get_page(self, page_id):
        return self.pages.get(str(page_id))

    def list_views(self):
        return list(self.views.values())

    def active_view(self):
        return self.views.get(self.active_view_id)

    def active_page(self):
        return self.pages.get(self.active_page_id)

    def update_page_params(self, page_id, params, recompute=False):
        self.updates.append((str(page_id), dict(params), bool(recompute)))
        page = self.pages.get(str(page_id))
        if page is not None:
            page.provenance["params"].update(params)
        return SimpleNamespace(ok=True)


def _make_smoothing_env():
    app = _ensure_qapp()
    kernel = make_harness_kernel()
    workspace = _FakeWorkspace()

    class _WorkspacePlugin(BandScopePlugin):
        def activate(self, ctx):
            ctx.register_service(CORE_WORKSPACE, workspace, version="2.0")

    kernel.activate(_WorkspacePlugin(), plugin_id="builtin.workspace", version="2.0.0")
    instance = kernel.activate(
        DisplayControlsPlugin(),
        plugin_id="builtin.display_controls",
        version="2.0.0",
    )
    return app, kernel, instance.context, instance.context.get_service(STATE_SERVICE_ID), workspace


class DisplaySmoothingPureTests(unittest.TestCase):
    def test_normalize_and_cycle(self):
        self.assertEqual(normalize_display_smoothing(None), SMOOTHING_OFF)
        self.assertEqual(normalize_display_smoothing("invalid"), SMOOTHING_OFF)
        self.assertEqual(normalize_display_smoothing("  SOFT "), SMOOTHING_SOFT)
        self.assertEqual(normalize_display_smoothing("Smooth"), SMOOTHING_SMOOTH)
        self.assertEqual(next_display_smoothing(SMOOTHING_OFF), SMOOTHING_SOFT)
        self.assertEqual(next_display_smoothing(SMOOTHING_SOFT), SMOOTHING_SMOOTH)
        self.assertEqual(next_display_smoothing(SMOOTHING_SMOOTH), SMOOTHING_OFF)

    def test_2d_params_screen_and_vector(self):
        self.assertEqual(smoothing_2d_params("off"), ("nearest", False))
        self.assertEqual(smoothing_2d_params("off", vector_export=True), ("nearest", True))
        self.assertEqual(smoothing_2d_params("soft"), ("bilinear", True))
        self.assertEqual(smoothing_2d_params("smooth"), ("spline16", True))
        self.assertEqual(smoothing_2d_params("smooth", vector_export=True), ("spline16", True))

    def test_effective_volume_quality_priority(self):
        base_explicit = new_render_quality()
        self.assertEqual(
            effective_volume_quality(base_explicit, "off"),
            {"mode": "explicit", "interpolation": "nearest", "resting": "standard", "jittering": False},
        )
        self.assertEqual(
            effective_volume_quality(legacy_render_quality(), "off"),
            {"mode": "legacy", "interpolation": "nearest", "resting": "standard", "jittering": False},
        )
        self.assertEqual(
            effective_volume_quality(legacy_render_quality(), "soft"),
            {"mode": "explicit", "interpolation": "linear", "resting": "standard", "jittering": False},
        )
        self.assertEqual(
            effective_volume_quality(base_explicit, "smooth"),
            {"mode": "explicit", "interpolation": "linear", "resting": "fine", "jittering": True},
        )
        # Existing callers without jittering key keep identical 3-key shape.
        self.assertEqual(resolved_render_quality(new_render_quality()), new_render_quality())


class DisplaySmoothingRenderTests(unittest.TestCase):
    def test_render_2d_slice_applies_tri_state_and_preview_resample(self):
        data = np.zeros((4, 4), dtype=np.float64)
        data[:, 2:] = 10.0
        coords = {
            "X": np.linspace(-1.0, 1.0, 4),
            "Y": np.linspace(-1.0, 1.0, 4),
            "E": np.linspace(-2.0, 0.0, 4),
        }
        info = {"axis": 2, "index": 0}
        fig = Figure(figsize=(4, 3), dpi=100)
        canvas = FigureCanvasAgg(fig)
        ax = fig.add_subplot(111)
        for mode, expected_interp, expected_resample in (
            ("off", "nearest", False),
            ("soft", "bilinear", True),
            ("smooth", "spline16", True),
        ):
            VisualEngine.render_2d_slice(
                ax, canvas, data, info, (0, 50, 100), coords, smoothing=mode
            )
            self.assertEqual(ax._arpes_image.get_interpolation(), expected_interp)
            self.assertEqual(ax._arpes_image.get_resample(), expected_resample)

    def test_draw_map_helpers_apply_smoothing(self):
        arr = np.arange(16, dtype=np.float64).reshape(4, 4)
        rgba = np.ones((4, 4, 4), dtype=np.float32)
        transform = Map2DTransform(np.arange(4, dtype=np.float64), np.arange(4, dtype=np.float64))
        fig = Figure()
        ax = fig.add_subplot(111)
        img = draw_map_image(ax, arr, transform, smoothing="soft")
        self.assertEqual(img.get_interpolation(), "bilinear")
        self.assertTrue(img.get_resample())
        img_rgba = draw_map_rgba(ax, rgba, transform, smoothing="smooth")
        self.assertEqual(img_rgba.get_interpolation(), "spline16")
        self.assertTrue(img_rgba.get_resample())

    def test_stitch_path_segments_removes_transparent_seam(self):
        seg0_k = np.array([0.0, 1.0, 2.0])
        seg0_rgba = np.ones((4, 3, 4), dtype=np.float64)
        seg1_k = np.array([2.0, 3.0, 4.0])
        seg1_rgba = np.ones((4, 3, 4), dtype=np.float64)
        seg1_rgba[:, 0, 3] = 0.0  # shared node cleared for pcolormesh
        stitched_k, stitched_rgba = stitch_path_segments_rgba(
            [{"k": seg0_k, "rgba": seg0_rgba}, {"k": seg1_k, "rgba": seg1_rgba}]
        )
        np.testing.assert_allclose(stitched_k, np.array([0.0, 1.0, 2.0, 3.0, 4.0]))
        self.assertEqual(stitched_rgba.shape, (4, 5, 4))
        self.assertTrue(np.all(stitched_rgba[..., 3] == 1.0))

    @requires_opengl
    def test_volume_quality_and_publication_distinguish_tri_state(self):
        import pyvista as pv
        import vtk

        plotter = pv.Plotter(off_screen=True, window_size=(64, 64))
        try:
            session = VolumeRenderSession(plotter)
            data = np.linspace(0.0, 1.0, 8 * 8 * 8, dtype=np.float32).reshape(8, 8, 8)
            base = new_render_quality()
            q_off = effective_volume_quality(base, "off")
            q_soft = effective_volume_quality(base, "soft")
            q_smooth = effective_volume_quality(base, "smooth")

            session.render(data, (0, 50, 100), "linear", show_axes=False, quality_config=q_off, render=False)
            mapper = session.volume.mapper
            self.assertEqual(mapper.GetInterpolationMode(), vtk.VTK_NEAREST_INTERPOLATION)
            self.assertEqual(mapper.GetUseJittering(), 0)

            configure_volume_quality(session.volume, plotter, "exact", q_soft, publication=True)
            self.assertEqual(mapper.GetInterpolationMode(), vtk.VTK_LINEAR_INTERPOLATION)
            self.assertEqual(mapper.GetUseJittering(), 0)
            soft_dist = mapper.GetSampleDistance()

            configure_volume_quality(session.volume, plotter, "exact", q_smooth, publication=True)
            self.assertEqual(mapper.GetInterpolationMode(), vtk.VTK_LINEAR_INTERPOLATION)
            self.assertEqual(mapper.GetUseJittering(), 1)
            smooth_dist = mapper.GetSampleDistance()
            self.assertAlmostEqual(smooth_dist * 2.0, soft_dist, places=5)
        finally:
            plotter.close()


class DisplaySmoothingPublicationTests(unittest.TestCase):
    def test_render_2d_respects_mode_and_vector_hard_edge_resample(self):
        img = np.zeros((4, 4), dtype=np.float64)
        img[:, 2:] = 1.0
        style = resolve_style("2d", None)
        for mode, fmt, expected_interp, expected_resample in (
            ("off", "png", "nearest", False),
            ("off", "pdf", "nearest", True),
            ("soft", "png", "bilinear", True),
            ("smooth", "png", "spline16", True),
        ):
            snap = PublicationSnapshot(
                snapshot_id="s1",
                source_page_id="p1",
                source_page_title="test",
                page_kind="builtin:axis_integral",
                view="2d",
                view_family="2d",
                captured_at="2026-12-24T00:00:00",
                cmap_name="magma",
                levels_params=(0.0, 50.0, 100.0),
                locked_range=None,
                coords={},
                coord_sources={},
                coord_units={},
                source_desc="",
                source_revision=("p1", 1),
                payload={
                    "image": img,
                    "extent": (0.0, 1.0, 0.0, 1.0),
                    "level_info": {
                        "black_value": 0.0,
                        "gray_value": 0.5,
                        "white_value": 1.0,
                        "gamma_power": 1.0,
                        "data_min": 0.0,
                        "data_max": 1.0,
                        "colormap_start": 0.0,
                        "colormap_end": 1.0,
                    },
                    "display_smoothing": mode,
                },
            )
            fig = render_2d(snap, style, {}, OutputOptions(fmt=fmt), dpi=72)
            self.assertEqual(len(fig.axes[0].images), 1)
            artist = fig.axes[0].images[0]
            self.assertEqual(artist.get_interpolation(), expected_interp)
            self.assertEqual(artist.get_resample(), expected_resample)

    def test_render_path_slice_stitches_whole_image_when_smoothed(self):
        seg0 = {"k": np.array([0.0, 1.0, 2.0]), "rgba": np.ones((4, 3, 4), dtype=np.float64)}
        seg1_rgba = np.ones((4, 3, 4), dtype=np.float64)
        seg1_rgba[:, 0, 3] = 0.0
        seg1 = {"k": np.array([2.0, 3.0, 4.0]), "rgba": seg1_rgba}
        style = resolve_style("2d", None)
        snap = PublicationSnapshot(
            snapshot_id="ps1",
            source_page_id="p1",
            source_page_title="path",
            page_kind="builtin:path_slice",
            view="path_slice",
            view_family="2d",
            captured_at="2026-12-24T00:00:00",
            cmap_name="magma",
            levels_params=(0.0, 50.0, 100.0),
            locked_range=None,
            coords={},
            coord_sources={},
            coord_units={},
            source_desc="",
            source_revision=("p1", 1),
            payload={
                "path_segments": [seg0, seg1],
                "energy": np.linspace(0.0, 1.0, 4),
                "node_k": np.array([0.0, 2.0, 4.0]),
                "node_names": ["A", "B", "C"],
                "show_guides": False,
                "show_labels": False,
                "extent": (0.0, 4.0, 0.0, 1.0),
                "display_smoothing": "soft",
            },
        )
        fig = render_path_slice_publication(snap, style, {}, OutputOptions(fmt="png"), dpi=72)
        self.assertEqual(len(fig.axes[0].images), 1)
        self.assertEqual(fig.axes[0].images[0].get_interpolation(), "bilinear")
        self.assertTrue(fig.axes[0].images[0].get_resample())
        self.assertEqual(fig.axes[0].images[0].get_array().shape, (4, 5, 4))


class DisplaySmoothingWidgetAndServiceTests(unittest.TestCase):
    def setUp(self):
        _ensure_qapp()
        self._prev_theme = theme.current_theme()

    def tearDown(self):
        theme.set_theme(self._prev_theme, notify=False)

    def test_slot_contribution_uses_non_anchor_id_and_2d_3d_enabled(self):
        items = {item.item_id: item for item in build_slot_contributions()}
        entry = items["builtin.display_controls:smoothing"]
        self.assertEqual(entry.slot_id, "canvas.floating_toolbar")
        self.assertEqual(entry.anchor.relative_to, "anchor:tool.flip")
        self.assertEqual(entry.anchor.position, "after")
        self.assertTrue(entry.enabled_when.matches(WorkspaceContext(view_kind="2d")))
        self.assertTrue(entry.enabled_when.matches(WorkspaceContext(view_kind="3d")))
        self.assertFalse(entry.enabled_when.matches(WorkspaceContext(view_kind="1d")))

    def test_button_cycles_tristate_and_preserves_theme_inversion(self):
        app, kernel, ctx, service, workspace = _make_smoothing_env()
        workspace.add_page("p1", page_kind="builtin:axis_integral")
        workspace.add_view("v1", "p1")
        service.set_active("v1", "p1")
        button = ToolbarSmoothingButton(ctx=ctx, service=service)
        try:
            self.assertIsNone(button.property("buttonKind"))
            self.assertFalse(button.isCheckable())
            self.assertEqual(button.smoothing_mode(), "off")
            self.assertEqual(button.property("smoothingState"), "off")

            button.click()
            self.assertEqual(button.smoothing_mode(), "soft")
            self.assertEqual(service.display_smoothing(page_id="p1"), "soft")
            self.assertEqual(workspace.get_page("p1").provenance["params"][DISPLAY_SMOOTHING_KEY], "soft")
            # Must use display_only refresh (no recompute).
            matching = [u for u in workspace.updates if u[0] == "p1" and DISPLAY_SMOOTHING_KEY in u[1]]
            self.assertTrue(matching)
            self.assertFalse(matching[-1][2])

            button.click()
            self.assertEqual(button.smoothing_mode(), "smooth")
            theme.set_theme("light", notify=False)
            button.apply_theme()
            light_smooth_style = button.styleSheet()
            self.assertIn(theme.PALETTES["light"]["ACCENT"], light_smooth_style)

            theme.set_theme("dark", notify=False)
            theme.apply_widget_theme(button)
            dark_smooth_style = button.styleSheet()
            self.assertIn(theme.PALETTES["dark"]["ACCENT"], dark_smooth_style)

            button.click()
            self.assertEqual(button.smoothing_mode(), "off")
            dark_off_style = button.styleSheet()
            self.assertIn("transparent", dark_off_style)

            theme.set_theme("light", notify=False)
            button.apply_theme()
            light_off_style = button.styleSheet()
            self.assertIn("background-color: transparent", light_off_style)
            self.assertIn("border: 1px solid transparent", light_off_style)
            self.assertIn("border-color: transparent", light_off_style)

            # Icon helper works in both themes.
            self.assertFalse(vector_icon("display_smoothing", color="#FFFFFF").isNull())
        finally:
            button.deleteLater()
            process_events(app)
            kernel.shutdown()
            process_events(app)

    def test_multi_view_isolation(self):
        app, kernel, ctx, service, workspace = _make_smoothing_env()
        workspace.add_page("p1", page_kind="builtin:home")
        workspace.add_view("v1", "p1")
        workspace.add_page("p2", page_kind="builtin:axis_integral")
        workspace.add_view("v2", "p2")
        service.set_active("v1", "p1")
        button = ToolbarSmoothingButton(ctx=ctx, service=service)
        try:
            service.set_display_smoothing("smooth", page_id="p1", view_id="v1")
            service.set_display_smoothing("soft", page_id="p2", view_id="v2")
            self.assertEqual(button.smoothing_mode(), "smooth")

            workspace.set_active("v2", "p2")
            service.set_active("v2", "p2")
            self.assertEqual(button.smoothing_mode(), "soft")

            workspace.set_active("v1", "p1")
            service.set_active("v1", "p1")
            self.assertEqual(button.smoothing_mode(), "smooth")
        finally:
            button.deleteLater()
            process_events(app)
            kernel.shutdown()
            process_events(app)

    def test_publication_snapshot_freezes_smoothing_and_3d_quality(self):
        from bandscope.builtin.export.publication_state import publication_snapshot_from_data

        vol = np.linspace(0.0, 1.0, 4 * 4 * 4, dtype=np.float32).reshape(4, 4, 4)
        axes = tuple(
            AxisSpec(
                role=role,
                label=role,
                unit="",
                values=np.linspace(0.0, 1.0, 4),
                is_monotonic=True,
                is_uniform=True,
            )
            for role in ("X", "Y", "E")
        )
        snap_data = DataSnapshot(
            source_id="src1",
            page_id="p3d",
            kind=DataKind.VOLUME_3D,
            scope=DataScope.DISPLAYED_CURRENT,
            array=vol,
            axes=axes,
            data_generation=1,
            metadata={},
        )
        page = SimpleNamespace(
            page_id="p3d",
            source_id="src1",
            page_kind="builtin:home",
            title="3D",
            provenance={"params": {DISPLAY_SMOOTHING_KEY: "smooth"}},
        )
        pub_smooth = publication_snapshot_from_data(page, snap_data)
        self.assertEqual(pub_smooth.payload["display_smoothing"], "smooth")
        self.assertEqual(pub_smooth.payload["render_quality"]["interpolation"], "linear")
        self.assertEqual(pub_smooth.payload["render_quality"]["resting"], "fine")
        self.assertTrue(pub_smooth.payload["render_quality"]["jittering"])

        page_off = SimpleNamespace(
            page_id="p3d-off",
            source_id="src1",
            page_kind="builtin:home",
            title="3D Off",
            provenance={"params": {DISPLAY_SMOOTHING_KEY: "off"}},
        )
        pub_off = publication_snapshot_from_data(page_off, snap_data)
        self.assertEqual(pub_off.payload["display_smoothing"], "off")
        self.assertEqual(pub_off.payload["render_quality"]["interpolation"], "nearest")
        self.assertFalse(pub_off.payload["render_quality"]["jittering"])

    def test_home_page_serialize_preserves_and_normalizes_display_smoothing(self):
        from bandscope.builtin.display_controls.home_page import HomePageProvider

        provider = HomePageProvider()
        page = SimpleNamespace(
            provenance={"params": {DISPLAY_SMOOTHING_KEY: "soft", "e_flipped": True}}
        )
        payload = provider.serialize_page(page)
        self.assertEqual(payload[DISPLAY_SMOOTHING_KEY], "soft")
        self.assertEqual(provider.deserialize_page(payload, 1)[DISPLAY_SMOOTHING_KEY], "soft")
        self.assertEqual(
            provider.deserialize_page({DISPLAY_SMOOTHING_KEY: "bogus"}, 1)[DISPLAY_SMOOTHING_KEY],
            "off",
        )


if __name__ == "__main__":
    unittest.main()
