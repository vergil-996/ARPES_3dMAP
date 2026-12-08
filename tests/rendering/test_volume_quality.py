import unittest

import numpy as np
import pyvista as pv
import vtk
from vtkmodules.util.numpy_support import vtk_to_numpy

from bandscope.core.display_style import legacy_render_quality, new_display_style, new_render_quality
from bandscope.core.drawing_ratio import legacy_full_spacing
from bandscope.processing.display_transfer import (
    display_unit_distance,
    opacity_reference_distance,
)
from bandscope.processing.local_enhancement import resolve_display
from bandscope.rendering.render_core import VolumeRenderSession
from tests.support.environment import requires_opengl


@requires_opengl
class VolumeQualityTests(unittest.TestCase):
    def setUp(self):
        self.plotter = pv.Plotter(off_screen=True, window_size=(100, 80))
        self.addCleanup(self.plotter.close)
        self.session = VolumeRenderSession(self.plotter)
        self.data = np.random.default_rng(31).random((14, 12, 10), dtype=np.float32)

    def test_preview_resting_fine_and_native_interactor_are_explicit(self):
        quality = new_render_quality()
        self.session.render(
            self.data, (0, 50, 100), "linear", show_axes=False,
            quality="preview", quality_config=quality,
        )
        mapper = self.session.volume.mapper
        minimum = display_unit_distance(tuple(200.0 / (size - 1) for size in self.data.shape))
        self.assertEqual(mapper.GetInterpolationMode(), vtk.VTK_LINEAR_INTERPOLATION)
        self.assertEqual(mapper.GetAutoAdjustSampleDistances(), 0)
        self.assertEqual(mapper.GetInteractiveAdjustSampleDistances(), 0)
        self.assertAlmostEqual(mapper.GetSampleDistance(), 2.0 * minimum, places=5)
        native = self.plotter.iren.interactor
        self.assertAlmostEqual(native.GetDesiredUpdateRate(), 15.0)
        self.assertAlmostEqual(native.GetStillUpdateRate(), 2.0)

        self.session.render(
            self.data, (0, 50, 100), "linear", show_axes=False,
            quality="exact", quality_config=quality,
        )
        self.assertAlmostEqual(mapper.GetSampleDistance(), 0.5 * minimum, places=5)
        self.assertAlmostEqual(native.GetDesiredUpdateRate(), 2.0)
        quality["resting"] = "fine"
        self.session.render(
            self.data, (0, 50, 100), "linear", show_axes=False,
            quality="exact", quality_config=quality,
        )
        self.assertAlmostEqual(mapper.GetSampleDistance(), 0.25 * minimum, places=5)
        quality["interpolation"] = "nearest"
        self.session.render(
            self.data, (0, 50, 100), "linear", show_axes=False,
            quality="exact", quality_config=quality,
        )
        self.assertEqual(mapper.GetInterpolationMode(), vtk.VTK_NEAREST_INTERPOLATION)

        quality["interpolation"] = "linear"
        self.session._set_interactive_quality("exact", quality)
        self.session._set_interactive_quality("exact", legacy_render_quality())
        self.assertEqual(mapper.GetInterpolationMode(), vtk.VTK_NEAREST_INTERPOLATION)
        self.assertTrue(mapper.GetAutoAdjustSampleDistances())
        self.assertTrue(mapper.GetInteractiveAdjustSampleDistances())

    def test_masked_gpu_volume_configures_interpolation_on_volume_property(self):
        self.data[2:6, 3:7, :] = np.nan
        quality = new_render_quality()
        self.session.render(
            self.data, (0, 50, 100), "linear", show_axes=False,
            quality_config=quality,
        )
        mapper = self.session.volume.mapper
        prop = self.session.volume.GetProperty()
        self.assertIsInstance(mapper, vtk.vtkGPUVolumeRayCastMapper)
        self.assertIsNotNone(mapper.GetMaskInput())
        self.assertEqual(prop.GetInterpolationType(), vtk.VTK_LINEAR_INTERPOLATION)
        self.assertEqual(mapper.GetAutoAdjustSampleDistances(), 0)
        self.assertAlmostEqual(
            mapper.GetSampleDistance(),
            0.5 * display_unit_distance(tuple(200.0 / (size - 1) for size in self.data.shape)),
            places=5,
        )

        quality["interpolation"] = "nearest"
        self.session.render(
            self.data, (0, 50, 100), "linear", show_axes=False,
            quality_config=quality,
        )
        self.assertEqual(prop.GetInterpolationType(), vtk.VTK_NEAREST_INTERPOLATION)
        self.assertTrue(np.isnan(self.session.level_data[3, 4, 0]))

    def test_independent_channels_survive_color_opacity_and_plugin_changes(self):
        style = new_display_style()
        state = {"background": style, "regions": [], "common": False, "revision": 0}
        quality = new_render_quality()
        original = self.data.copy()
        gains = np.linspace(0.2, 1.4, self.data.shape[2], dtype=np.float32)

        def render(revision):
            state["revision"] = revision
            fields = resolve_display(
                {"view": "3d", "data": self.data, "full_shape": self.data.shape,
                 "coords": {key: np.arange(size) for key, size in zip(("X", "Y", "E"), self.data.shape)}},
                state,
            )
            fields["color_token"] = 1 if revision == 1 else 2
            fields["alpha_token"] = 1 if revision < 3 else 3
            self.session.render(
                self.data, style["levels"], "linear", show_axes=False,
                display_fields=fields, display_token=revision,
                opacity_multiplier=gains, quality_config=quality,
            )
            scalars = self.session.volume.mapper.GetInput().GetPointData().GetScalars()
            values = vtk_to_numpy(scalars).reshape(-1, 2).copy()
            return fields, values

        fields, first = render(1)
        science = vtk_to_numpy(self.session.grid.GetPointData().GetScalars())
        np.testing.assert_array_equal(science, original.ravel(order="F"))
        self.assertAlmostEqual(
            self.session.volume.GetProperty().GetScalarOpacityUnitDistance(),
            opacity_reference_distance(
                self.data.shape, legacy_full_spacing(self.data.shape)),
        )
        np.testing.assert_allclose(
            first[:, 1], np.clip(fields["alpha"] * gains[None, None, :], 0, 1).ravel(order="F"),
            rtol=1e-6, atol=1e-8,
        )
        state["background"]["levels"] = (10, 90, 90)
        _fields, second = render(2)
        self.assertFalse(np.array_equal(first[:, 0], second[:, 0]))
        np.testing.assert_array_equal(first[:, 1], second[:, 1])
        state["background"]["opacity"] = {"points": [[0.0, 0.0], [0.35, 0.0], [0.7, 0.8], [1.0, 1.0]]}
        _fields, third = render(3)
        np.testing.assert_array_equal(second[:, 0], third[:, 0])
        self.assertFalse(np.array_equal(second[:, 1], third[:, 1]))
        np.testing.assert_array_equal(self.data, original)


if __name__ == "__main__":
    unittest.main()
