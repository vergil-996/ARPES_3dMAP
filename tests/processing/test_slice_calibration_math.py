# -*- coding: utf-8 -*-
"""Synthetic unit tests for index-based uniform slice calibration math."""
from __future__ import annotations

import math
import unittest

import numpy as np

from bandscope.processing.energy_calibration import (
    axis_direction,
    axis_value_at_index,
    calibrate_axis_by_index,
    resolve_zero_index,
    shift_axis_zero_by_index,
)
from bandscope.processing.momentum_calibration import (
    calibrate_axes_uniform_by_index,
    shift_axes_zero_by_index,
)


class SliceCalibrationMathTests(unittest.TestCase):
    def test_three_point_3_4_5_triangle_gives_equal_step_on_both_axes(self):
        x = np.linspace(-2.0, 2.0, 9)
        y = np.linspace(-1.0, 5.0, 7)
        # dx = 3 grid cells, dy = 4 grid cells -> hypotenuse = 5 cells.
        # Target = 0.50 Å⁻¹ -> step = 0.10 Å⁻¹ on BOTH axes.
        result = calibrate_axes_uniform_by_index(
            x, y, (1.0, 1.0), (4.0, 5.0), 0.50, unit="Å⁻¹", zero_point=(4.0, 1.0)
        )
        self.assertAlmostEqual(result.source_distance, 5.0, places=12)
        self.assertAlmostEqual(result.scale, 0.10, places=12)
        np.testing.assert_allclose(np.diff(result.x), 0.10, rtol=1e-12, atol=1e-12)
        np.testing.assert_allclose(np.diff(result.y), 0.10, rtol=1e-12, atol=1e-12)
        self.assertAlmostEqual(result.x[4], 0.0, places=12)
        self.assertAlmostEqual(result.y[1], 0.0, places=12)
        self.assertEqual(result.unit, "Å⁻¹")

    def test_three_point_preserves_axis_directions_and_effective_zero(self):
        # Descending x with zero at index 3, ascending y with off-screen zero at index 5.
        x = np.array([3.0, 2.0, 1.0, 0.0, -1.0])
        y = np.array([-5.0, -4.0, -3.0, -2.0])
        result = calibrate_axes_uniform_by_index(
            x, y, (0.0, 0.0), (3.0, 0.0), 0.60, unit="Å⁻¹", zero_point=None
        )
        self.assertEqual(axis_direction(result.x), -1.0)
        self.assertEqual(axis_direction(result.y), 1.0)
        self.assertAlmostEqual(result.scale, 0.20, places=12)
        np.testing.assert_allclose(result.x, [0.60, 0.40, 0.20, 0.0, -0.20], atol=1e-12)
        np.testing.assert_allclose(result.y, [-1.0, -0.80, -0.60, -0.40], atol=1e-12)

    def test_nonuniform_energy_rebuilds_uniform_grid_keeping_zero_and_direction(self):
        # Ascending non-uniform: 0, 0.10, 0.40 eV; zero at index 0.
        e_asc = np.array([0.0, 0.10, 0.40])
        res = calibrate_axis_by_index(e_asc, 0.0, 2.0, 0.80, unit="eV")
        np.testing.assert_allclose(res.energy, [0.0, 0.40, 0.80], atol=1e-12)
        self.assertEqual(res.unit, "eV")

        # Descending: 0.40, 0.10, 0.0 eV; zero at index 2.
        e_desc = np.array([0.40, 0.10, 0.0])
        res_d = calibrate_axis_by_index(e_desc, 0.0, 2.0, 0.80, unit="eV")
        np.testing.assert_allclose(res_d.energy, [0.80, 0.40, 0.0], atol=1e-12)

        # Crossing lines (first > second) still preserves original direction!
        res_cross_asc = calibrate_axis_by_index(e_asc, 2.0, 0.0, 0.80, unit="eV")
        np.testing.assert_allclose(res_cross_asc.energy, [0.0, 0.40, 0.80], atol=1e-12)
        res_cross_desc = calibrate_axis_by_index(e_desc, 2.0, 0.0, 0.80, unit="eV")
        np.testing.assert_allclose(res_cross_desc.energy, [0.80, 0.40, 0.0], atol=1e-12)

    def test_zero_shift_handles_fractional_and_offscreen_indices(self):
        axis = np.array([-1.0, -0.6, -0.2])
        zero_idx = resolve_zero_index(axis, target_value=0.0)
        self.assertAlmostEqual(zero_idx, 2.5, places=12)
        self.assertAlmostEqual(axis_value_at_index(axis, 2.5), 0.0, places=12)

        shifted = shift_axis_zero_by_index(axis, 1.5)
        np.testing.assert_allclose(shifted, [-0.6, -0.2, 0.2], atol=1e-12)

        sx, sy = shift_axes_zero_by_index(np.array([0.0, 1.0, 2.0]), np.array([10.0, 8.0, 6.0]), (0.5, 2.5))
        np.testing.assert_allclose(sx, [-0.5, 0.5, 1.5], atol=1e-12)
        np.testing.assert_allclose(sy, [5.0, 3.0, 1.0], atol=1e-12)

    def test_invalid_inputs_rejected(self):
        x = np.linspace(0.0, 1.0, 5)
        y = np.linspace(0.0, 1.0, 5)
        with self.assertRaises(ValueError):
            calibrate_axes_uniform_by_index(x, y, (1.0, 1.0), (1.0, 1.0), 0.5)
        with self.assertRaises(ValueError):
            calibrate_axes_uniform_by_index(x, y, (0.0, 0.0), (2.0, 0.0), 0.0)
        with self.assertRaises(ValueError):
            calibrate_axes_uniform_by_index(x, y, (0.0, 0.0), (2.0, 0.0), -1.0)
        with self.assertRaises(ValueError):
            calibrate_axes_uniform_by_index(x, y, (0.0, 0.0), (2.0, 0.0), math.nan)
        with self.assertRaises(ValueError):
            calibrate_axis_by_index(x, 2.0, 2.0, 0.5)
        with self.assertRaises(ValueError):
            calibrate_axis_by_index(x, 0.0, 2.0, -0.2)
        with self.assertRaises(ValueError):
            calibrate_axis_by_index(x, 0.0, 2.0, math.inf)


if __name__ == "__main__":
    unittest.main()
