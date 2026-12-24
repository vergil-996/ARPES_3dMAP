import unittest
from types import SimpleNamespace

import numpy as np

from bandscope.builtin.export.publication_state import publication_snapshot_from_data
from bandscope.builtin.slicing.path_pages import compute_path_model
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.core.drawing_ratio import DrawingRatio, resolve_default
from bandscope.core.path_slice import PathNode, PathSegmentStyle, PathSliceModel
from bandscope.exporting.publication_export import _freeze_path_slice
from bandscope.exporting.publication_models import (
    OutputOptions,
    PublicationSnapshot,
    recommended_path_slice_size_mm,
    resolve_style,
)
from bandscope.exporting.publication_renderers import render_snapshot
from bandscope.processing.path_slice import MomentumCalibration, PathSliceSampler
from bandscope.rendering.drawing_geometry import path_slice_aspect


class PathSlicePublicationTests(unittest.TestCase):
    def setUp(self):
        self.model = PathSliceModel(
            [PathNode(0, 1, "Γ"), PathNode(2, 1, "K"), PathNode(2, 3, "M")],
            [PathSegmentStyle(), PathSegmentStyle()], viewport=[0, 1],
        )
        volume = np.arange(4 * 5 * 3, dtype=float).reshape(4, 5, 3)
        self.sample = PathSliceSampler().sample(
            volume, np.array([-1.0, 0.0, 1.0]), self.model,
            MomentumCalibration.create(np.arange(4), np.arange(5)),
        )
        self.snapshot = PublicationSnapshot(
            snapshot_id="path", source_page_id="path", source_page_title="路径",
            page_kind="path_slice", view="path_slice", view_family="2d",
            captured_at="2026-11-20T00:00:00", cmap_name="magma",
            levels_params=(0, 50, 100), locked_range=None,
        )

    def freeze(self):
        context = {
            "path_sample": self.sample, "path_model": self.model,
            "title": "路径切片 Γ–K–M", "display_e_flip": False,
        }
        window = SimpleNamespace(_axis_label_text=lambda _key: "E (eV)")
        _freeze_path_slice(window, self.snapshot, context)

    def test_publication_uses_full_path_not_scrolled_viewport(self):
        self.freeze()
        self.assertEqual(self.snapshot.payload["extent"][:2], [0.0, 4.0])
        figure = render_snapshot(
            self.snapshot, resolve_style("2d", "2d_boxed"), {},
            OutputOptions(dpi=120), dpi=120,
        )
        ax = figure.axes[0]
        self.assertEqual(ax.get_xlim(), (0.0, 4.0))
        self.assertEqual(len(ax.lines), 3)
        self.assertEqual([text.get_text() for text in ax.texts], ["Γ", "K", "M"])
        self.assertEqual(len(ax.get_xticks()), 0)
        figure.clear()

    def test_publication_preserves_independent_annotation_flags(self):
        self.model.show_guides = False
        self.model.show_labels = True
        self.freeze()
        figure = render_snapshot(
            self.snapshot, resolve_style("2d", "2d_boxed"), {},
            OutputOptions(dpi=120), dpi=120,
        )
        ax = figure.axes[0]
        self.assertEqual(len(ax.lines), 0)
        self.assertEqual(len(ax.texts), 3)
        figure.clear()


class _FakePathDataService:
    def __init__(self, volume, x_vals, y_vals, e_vals, *, ratio=None, unit_xy="Å⁻¹", unit_e="eV"):
        self._volume = np.asarray(volume, dtype=np.float64)
        self._axes = (
            AxisSpec(role="X", label="kx", unit=unit_xy, values=np.asarray(x_vals, dtype=np.float64), is_monotonic=True, is_uniform=True),
            AxisSpec(role="Y", label="ky", unit=unit_xy, values=np.asarray(y_vals, dtype=np.float64), is_monotonic=True, is_uniform=True),
            AxisSpec(role="E", label="E", unit=unit_e, values=np.asarray(e_vals, dtype=np.float64), is_monotonic=True, is_uniform=True),
        )
        self._ratio = ratio or DrawingRatio()
        self._default = resolve_default(
            {"X": self._axes[0].values, "Y": self._axes[1].values, "E": self._axes[2].values},
            {"X": "file" if unit_xy else "index", "Y": "file" if unit_xy else "index", "E": "file" if unit_e else "index"},
            {"X": unit_xy, "Y": unit_xy, "E": unit_e},
        )

    def list_axes(self, _source_id):
        return self._axes

    def default_drawing_ratio(self, _source_id):
        return self._default

    def drawing_ratio(self, _source_id):
        return self._ratio

    def capture_view_data(self, *, page_id=None, scope="source_raw", include_source_transforms=True):
        return DataSnapshot(
            scope=DataScope.SOURCE_RAW,
            kind=DataKind.VOLUME_3D,
            source_id="src-1",
            array=self._volume,
            axes=self._axes,
            data_generation=1,
            page_id=page_id,
            metadata={},
        )


class PathSliceV2PublicationTests(unittest.TestCase):
    def _make_page_and_service(self, *, seg0_style=None, seg1_style=None, ratio=None):
        nx, ny, ne = 10, 10, 8
        x = np.linspace(-1.0, 1.0, nx)
        y = np.linspace(-1.0, 1.0, ny)
        e = np.linspace(-0.5, 0.5, ne)
        volume = np.linspace(0.0, 100.0, nx * ny * ne, dtype=np.float64).reshape(nx, ny, ne)
        service = _FakePathDataService(volume, x, y, e, ratio=ratio)
        model = PathSliceModel(
            nodes=[PathNode(0, 0, "Γ"), PathNode(9, 0, "K"), PathNode(9, 9, "M"), PathNode(0, 9, "Γ'")],
            segments=[
                seg0_style or PathSegmentStyle(),
                seg1_style or PathSegmentStyle(),
                PathSegmentStyle(),
            ],
            selected=[0],
            viewport=[0.0, 1.0],
        )
        params = {}
        model.write_params(params)
        page = SimpleNamespace(
            page_id="page-path",
            source_id="src-1",
            page_kind="builtin:path_slice",
            title="路径切片 Γ–K–M–Γ'",
            provenance={"params": params},
        )
        return page, service

    def test_publication_snapshot_applies_segment_levels_and_colormap_clipping(self):
        default_page, service = self._make_page_and_service()
        default_data, _sample, _model, _meta = compute_path_model(default_page, service, PathSliceSampler())
        default_pub = publication_snapshot_from_data(default_page, default_data, data_service=service)

        adjusted_style = PathSegmentStyle(
            black=20.0, gray=35.0, white=80.0, colormap_start=0.25, colormap_end=0.75,
        )
        adjusted_page, _ = self._make_page_and_service(seg0_style=adjusted_style)
        adjusted_data, _sample2, _model2, _meta2 = compute_path_model(adjusted_page, service, PathSliceSampler())
        adjusted_pub = publication_snapshot_from_data(adjusted_page, adjusted_data, data_service=service)

        self.assertEqual(default_pub.view, "path_slice")
        self.assertEqual(adjusted_pub.view, "path_slice")
        self.assertFalse(
            np.allclose(
                default_pub.payload["path_segments"][0]["rgba"],
                adjusted_pub.payload["path_segments"][0]["rgba"],
            )
        )
        cbar = adjusted_pub.payload["path_colorbar"]
        self.assertIsNotNone(cbar)
        self.assertAlmostEqual(cbar["level_info"]["colormap_start"], 0.25)
        self.assertAlmostEqual(cbar["level_info"]["colormap_end"], 0.75)
        self.assertAlmostEqual(cbar["level_info"]["black_pos"], 0.20)
        self.assertAlmostEqual(cbar["level_info"]["white_pos"], 0.80)

    def test_path_slice_aspect_and_recommended_size_not_forced_square(self):
        page, service = self._make_page_and_service()
        data, _sample, _model, _meta = compute_path_model(page, service, PathSliceSampler())
        pub = publication_snapshot_from_data(page, data, data_service=service)

        aspect = path_slice_aspect(service, "src-1")
        self.assertIsNotNone(aspect)
        self.assertAlmostEqual(pub.payload["aspect"], aspect)
        # 3 segments of length 2.0 Å⁻¹ each => total k span = 6.0 Å⁻¹ (3× single axis span of 2.0)
        rec_w, rec_h = recommended_path_slice_size_mm(pub)
        self.assertGreater(rec_w, rec_h * 1.8)

        # Direct render with default OutputOptions (height_mm=None) uses physical aspect, not square
        fig = render_snapshot(pub, resolve_style("2d", "2d_boxed"), {}, OutputOptions(dpi=120), dpi=120)
        w_in, h_in = fig.get_size_inches()
        self.assertGreater(w_in, h_in * 1.8)
        fig.clear()

        # Explicit user width/height is still respected
        fig_custom = render_snapshot(
            pub, resolve_style("2d", "2d_boxed"), {},
            OutputOptions(width_mm=140.0, height_mm=60.0, dpi=120), dpi=120,
        )
        cw_in, ch_in = fig_custom.get_size_inches()
        self.assertAlmostEqual(cw_in * 25.4, 140.0, places=1)
        self.assertAlmostEqual(ch_in * 25.4, 60.0, places=1)
        fig_custom.clear()


if __name__ == "__main__":
    unittest.main()
