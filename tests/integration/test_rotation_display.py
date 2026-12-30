"""Native-lattice pictures must not replace the fixed-grid analysis result."""
from dataclasses import replace
import io
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest

import numpy as np
from scipy.ndimage import rotate

from bandscope.builtin.canvas.surfaces import BuiltinSurface2D, BuiltinSurface3D
from bandscope.builtin.display_controls.home_page import HomePageProvider
from bandscope.builtin.export.publication_state import publication_snapshot_from_data
from bandscope.builtin.slicing.axis_pages import AxisIntegralProvider, compute_axis_slice_model
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.core.crop_model import CropSelection
from bandscope.core.display_style import new_display_style
from bandscope.exporting.publication_models import OutputOptions, resolve_style
from bandscope.exporting.publication_renderers import render_snapshot, save_figure
from bandscope.rendering.rotation_grid import rotation_grid
from tests.support.enhancement import region
from tests.support.environment import requires_opengl


class RotationDisplayTests(unittest.TestCase):
    def setUp(self):
        from PyQt5.QtWidgets import QApplication

        self.app = QApplication.instance() or QApplication([])
        # Non-square: a rotation in normalized axes would move this point too far.
        data = np.zeros((19, 13, 7), np.float32)
        data[12, 6, 2:5] = [1, 3, 5]
        data[8, 5, 3] = 0.5
        data[3, 8, 1] = 0.75  # Rotates into both side-plane intervals at 37 degrees.
        self.source = DataSnapshot(
            scope=DataScope.SOURCE_RAW, kind=DataKind.VOLUME_3D, source_id="source",
            array=data, data_generation=1,
            axes=tuple(AxisSpec(role, role, "", np.arange(size, dtype=float), True, True)
                       for role, size in zip("XYE", data.shape)),
        )
        self.data = SimpleNamespace(
            capture_view_data=lambda **kw: self.source,
            list_axes=lambda source_id: self.source.axes,
        )

    @staticmethod
    def page(angle, **params):
        return SimpleNamespace(page_id="p", source_id="source", title="XY",
                               provenance={"params": dict(params, rotation_deg=angle)})

    def axis(self, angle, axis=2, **params):
        page = self.page(angle, axis_index=axis, low=2, up=4, **params)
        model, _ = compute_axis_slice_model(page, self.data)
        return page, model

    @staticmethod
    def unit_position(image, x, y):
        """Project the center of one original pixel to output-axis units."""
        x0, x1, y0, y1 = image.get_extent()
        ny, nx = image.get_array().shape[:2]
        point = [x0 + (x + .5) * (x1 - x0) / nx, y0 + (y + .5) * (y1 - y0) / ny]
        return image.axes.transAxes.inverted().transform(image.get_transform().transform(point))

    @staticmethod
    def pixel(ax, rgba, u, v):
        x, y = ax.transAxes.transform((u, v))
        return rgba[rgba.shape[0] - 1 - int(y), int(x)]

    def test_corner_fill_tracks_palette_and_preview_without_covering_erasures(self):
        from matplotlib import colormaps

        surface = BuiltinSurface2D()
        self.addCleanup(surface.dispose)
        for name, start in (("magma", 0.), ("viridis_r", .25)):
            params = {"colormap": name}
            if start:
                params["display_style"] = new_display_style(colormap_range=(start, .9))
            expected = colormaps[name](start, bytes=True)
            for angle in (30, -30, 30, 0):
                _, model = self.axis(angle, **params)
                surface.render_map_snapshot(model, rotation_preview=True)
                surface.canvas.draw()
                self.assertEqual(len(surface.ax.patches), int(angle != 0))
                if angle:
                    pixels = np.asarray(surface.canvas.buffer_rgba())
                    for u in (.03, .97):
                        for v in (.03, .97):
                            np.testing.assert_array_equal(self.pixel(surface.ax, pixels, u, v), expected)

        erase = CropSelection("2d", ("X", "Y"), (8, 10, 5, 7), operation="erase", rotation_angle=30)
        page, model = self.axis(30, **params, crop_regions=[erase.to_dict()])
        frozen = publication_snapshot_from_data(page, model)
        options = OutputOptions(dpi=120, transparent=True)
        fig = render_snapshot(frozen, resolve_style("2d", None), {}, options)
        self.addCleanup(fig.clear)
        with tempfile.TemporaryDirectory() as output:
            from PIL import Image

            path = Path(output) / "corners.png"
            save_figure(fig, str(path), options)
            with Image.open(path) as image:
                pixels = np.asarray(image.convert("RGBA"))
        np.testing.assert_array_equal(self.pixel(fig.axes[0], pixels, .03, .03), expected)
        self.assertEqual(self.pixel(fig.axes[0], pixels, .5, .5)[3], 0)
        self.assertEqual(pixels[0, 0, 3], 0)

    def test_xy_drag_commit_return_and_restore_preserve_original_peaks(self):
        surface = BuiltinSurface2D()
        self.addCleanup(surface.dispose)
        native = self.source.array[:, :, 2:5].sum(axis=2).T
        for angle in [0, 30, -17, 90, 0]:
            _, model = self.axis(angle)
            expected = rotate(self.source.array, angle, reshape=False, order=1)[:, :, 2:5].sum(axis=2)
            np.testing.assert_allclose(model.array, expected.T, atol=1e-6)
            for preview in [True, False]:
                surface.render_map_snapshot(model, rotation_preview=preview)
                artist = surface.ax.images[0]
                np.testing.assert_array_equal(artist.get_array(), native)
                rad = np.deg2rad(angle)
                expected = (surface._transform.display_unit_from_data(9 + 3*np.cos(rad), 6 + 3*np.sin(rad))
                            if angle else (12.5/19, 6.5/13))
                np.testing.assert_allclose(self.unit_position(artist, 12, 6), expected)
                self.assertEqual(surface._rotation_deg, 0)
            surface.restore_view_state(surface.export_view_state())
            np.testing.assert_array_equal(surface.ax.images[0].get_array(), native)

    def test_cropped_image_and_exports_share_the_source_center(self):
        page, model = self.axis(30, crop_rect=dict(x_low=4, x_up=16, y_low=3, y_up=9))
        frozen = publication_snapshot_from_data(page, model)
        np.testing.assert_array_equal(frozen.payload["image"], model.array)
        self.assertLess(model.array.max(), 9)
        expected = [(9 + 3*np.cos(np.pi/6) - 4)/12, (6 + 1.5 - 3)/6]
        with tempfile.TemporaryDirectory() as output:
            for fmt in ["png", "svg", "pdf"]:
                options = OutputOptions(dpi=120, fmt=fmt)
                figure = render_snapshot(frozen, resolve_style("2d", None), {}, options)
                try:
                    artist = figure.axes[0].images[0]
                    self.assertEqual(artist.get_array().max(), 9)
                    np.testing.assert_allclose(self.unit_position(artist, 12, 6), expected)
                    path = Path(output) / ("rotated." + fmt)
                    save_figure(figure, str(path), options)
                    self.assertGreater(path.stat().st_size, 500)
                finally:
                    figure.clear()

    def test_side_planes_still_use_interpolated_intensities(self):
        rotated = rotate(self.source.array, 37, reshape=False, order=1)
        for axis in (0, 1):
            _, model = self.axis(37, axis)
            self.assertIsNone(rotation_grid(model.metadata))
            self.assertGreater(model.array.max(), 0)
            np.testing.assert_allclose(model.array, rotated.take([2, 3, 4], axis=axis).sum(axis=axis).T,
                                       atol=1e-6)

    def test_flipped_xy_picture_keeps_the_same_crop_and_orientation_in_publication(self):
        page, model = self.axis(-30, e_flipped=True, display_style=new_display_style(),
                                crop_rect=dict(x_low=5, x_up=16, y_low=1, y_up=9))
        surface = BuiltinSurface2D()
        self.addCleanup(surface.dispose)
        surface.render_map_snapshot(model)
        canvas = surface.ax.images[0]
        frozen = publication_snapshot_from_data(page, model)
        fig = render_snapshot(frozen, resolve_style("2d", None), {}, OutputOptions(dpi=120))
        self.addCleanup(fig.clear)
        publication = fig.axes[0].images[0]
        np.testing.assert_array_equal(publication.get_array(), canvas.get_array())
        expected = surface._transform.display_unit_from_data(9 + 3*np.cos(np.pi/6), 4.5)
        for image in (canvas, publication):
            np.testing.assert_allclose(self.unit_position(image, 12, 6), expected)

    def test_spectrum_input_and_npz_keep_the_interpolated_grid(self):
        page, display = self.axis(30)
        provider = AxisIntegralProvider()
        numeric = provider.compute_analysis_snapshot(page, self.data)
        self.assertIsNone(rotation_grid(numeric.metadata))
        np.testing.assert_array_equal(numeric.array, display.array)
        self.assertLess(numeric.array.max(), 9)
        payload = provider.export_payload(page, "npz", self.data)
        with np.load(io.BytesIO(payload.data)) as saved:
            np.testing.assert_array_equal(saved["intensity"], numeric.array)

    def test_automatic_and_locked_color_ranges(self):
        for locked, high in [(None, 9.), ((0., 20.), 20.)]:
            page, model = self.axis(30, display_style=new_display_style(),
                                    local_enhancement={"regions": [], "background_locked_range": locked})
            grid = rotation_grid(model.metadata)
            fields = grid.display_fields(model.metadata["enhancement"])
            self.assertAlmostEqual(fields["color"][6, 12], 9. / high, places=6)
            frozen = publication_snapshot_from_data(page, model)
            self.assertEqual(frozen.payload["level_info"]["data_max"], high)

    def test_volume_crop_and_erase_mask_the_same_native_samples_as_xy(self):
        boxes = [CropSelection("3d", tuple("XYE"), bounds, rotation_angle=30,
                               operation=op).to_dict() for op, bounds in (
            ("crop", (4, 16, 3, 10, 1, 5)), ("erase", (6, 10, 2, 6, 1, 5)))]
        page, xy = self.axis(30, crop_regions=boxes)
        model = HomePageProvider().compute_render_model(page, self.data, None)
        grid = rotation_grid(model.metadata)
        self.assertEqual(grid.origin, (4, 3))
        self.assertEqual(grid.size, (13, 8))
        np.testing.assert_array_equal(grid.samples[12, 6], [0, 1, 3, 5, 0])
        self.assertTrue(np.isnan(grid.samples[8, 5]).all())
        self.assertTrue(np.isnan(grid.samples[0, 0]).all())
        image = rotation_grid(xy.metadata)
        self.assertEqual(image.samples[12, 6], 9)
        self.assertTrue(np.isnan(image.samples[8, 5]))
        frozen = publication_snapshot_from_data(page, model)
        self.assertEqual(grid.source_bounds(frozen.payload["data_bounds"]), (0, 18, 0, 12, 1, 5))
        self.assertEqual(frozen.payload["data_bounds"], (4, 16, 3, 10, 1, 5))
        self.assertIsNotNone(frozen.payload["clip_render_bounds"])

    def test_post_rotation_denoising_has_priority_over_the_source_picture(self):
        page, model = self.axis(30)
        filtered = replace(model, array=np.full_like(model.array, 10),
                           metadata={**model.metadata, "page_denoise_applied_id": page.page_id})
        self.assertIsNone(rotation_grid(filtered.metadata))
        frozen = publication_snapshot_from_data(page, filtered)
        self.assertNotIn("rotation_grid", frozen.payload)
        np.testing.assert_array_equal(frozen.payload["image"], filtered.array)

    def test_single_plane_and_time_change(self):
        raw = self.source
        for factor in (1, 2):
            frame = replace(raw, array=raw.array * factor)
            plane = replace(frame, kind=DataKind.MAP_2D, axes=frame.axes[:2],
                            array=frame.array[:, :, 3], rotation_deg=30,
                            metadata={"slice": {"axis": "E", "index": 3}, "array_axis_order": (0, 1)})
            self.data.capture_view_data = lambda scope, **kw: frame if scope == "source_raw" else plane
            model = HomePageProvider().compute_render_model(self.page(30), self.data, None)
            grid = rotation_grid(model.metadata)
            self.assertFalse(grid.samples.flags.writeable)
            self.assertEqual(grid.samples[12, 6], 3 * factor)
            np.testing.assert_allclose(model.array, rotate(plane.array, 30, reshape=False, order=1).T,
                                       atol=1e-6)

    def test_region_styles_follow_output_positions_and_preserve_mask(self):
        style = new_display_style(colormap_range=(0, .25))
        local = region(1, (10, 13, 7, 10), style=new_display_style(colormap_range=(.75, 1)))
        page, model = self.axis(30, display_style=style,
                                local_enhancement={"background": style, "regions": [local]})
        grid = rotation_grid(model.metadata)
        fields = grid.display_fields(model.metadata["enhancement"])
        self.assertGreaterEqual(fields["color"][6, 12], .75)
        self.assertLessEqual(fields["color"][5, 8], .25)
        saved = publication_snapshot_from_data(page, model)
        np.testing.assert_array_equal(saved.payload["enhancement"]["color"], fields["color"])
        valid = np.ones(model.array.T.shape, bool)
        valid[10:14, 7:11] = False
        masked = grid.masked(valid)
        self.assertTrue(np.isnan(masked.samples[12, 6]))
        self.assertEqual(masked.samples[8, 5], .5)

    @requires_opengl
    def test_volume_uses_native_texture_and_resets_transform_on_zero(self):
        import pyvista as pv
        from bandscope.rendering.render_core import VolumeRenderSession

        plotter = pv.Plotter(off_screen=True, window_size=(200, 180))
        self.addCleanup(plotter.close)
        surface = BuiltinSurface3D(show_axes=False)
        self.addCleanup(surface.dispose)
        surface.native_backend = True
        surface.plotter = plotter
        session = surface.volume_session = VolumeRenderSession(plotter)
        for angle in (30, -42, 0):
            page = self.page(angle, display_style=new_display_style())
            model = HomePageProvider().compute_render_model(page, self.data, None)
            surface.set_render_model(model)
            np.testing.assert_allclose(model.array, rotate(self.source.array, angle, reshape=False, order=1),
                                       atol=1e-6)
            np.testing.assert_array_equal(session.level_data, self.source.array)
            self.assertEqual(session.level_info["data_max"], self.source.array.max())
            actor = session.volume
            if angle:
                spacing = session.grid.spacing
                point = np.array([12, 6, 3])*spacing
                rad = np.deg2rad(angle)
                expected = np.array([9 + 3*np.cos(rad), 6 + 3*np.sin(rad), 3])*spacing
                np.testing.assert_allclose(actor.GetMatrix().MultiplyPoint([*point, 1])[:3], expected)
                self.assertEqual(actor.mapper.GetNumberOfClippingPlanes(), 6)
                frozen = publication_snapshot_from_data(page, model)
                np.testing.assert_array_equal(frozen.payload["rotation_grid"].samples, self.source.array)
                self.assertEqual(frozen.payload["level_info"]["data_max"], self.source.array.max())
                if angle == 30:
                    frozen.camera = surface.camera_snapshot()
                    fig = render_snapshot(frozen, resolve_style("3d", None), {}, OutputOptions(dpi=96))
                    self.addCleanup(fig.clear)
                    self.assertGreater(np.ptp(fig.axes[0].images[0].get_array()), 0)
                self.assertTrue(surface.preview_volume_rotation(angle + 10))
                rad = np.deg2rad(angle + 10)
                expected = np.array([9 + 3*np.cos(rad), 6 + 3*np.sin(rad), 3])*spacing
                np.testing.assert_allclose(actor.GetMatrix().MultiplyPoint([*point, 1])[:3], expected)
            else:
                self.assertTrue(actor.GetMatrix().IsIdentity())
                self.assertEqual(actor.mapper.GetNumberOfClippingPlanes(), 0)
