import unittest
from dataclasses import replace
from itertools import permutations

import numpy as np
from scipy.ndimage import rotate

from bandscope.core.crop_model import CropSelection
from bandscope.processing.scientific_analysis import Rejected, Snapshot, measure
from tests.support.agent_science import DEVELOPMENT, HOLDOUT, pair


def snapshot(example):
    return Snapshot(example.data, example.coords, (0, 0), True)


class ScientificAnalysis(unittest.TestCase):
    def test_plane_operations_follow_axis_permutations_on_unstructured_data(self):
        # Independent masks in the original order. No spectral geometry or named material.
        keys = ("X", "Y", "E")
        raw = np.random.default_rng(96).normal(size=(13, 15, 19, 7))
        raw[4, 3, 8, 0] = np.nan
        a, b, c = np.ogrid[:13, :15, :19]
        boxes = [[1, 5, 3, 10], [4, 9, 7, 11]]
        planes = (c >= 4) & (c <= 13)
        mask = (((a >= 1) & (a <= 5) & (b >= 3) & (b <= 10)) |
                ((a >= 4) & (a <= 9) & (b >= 7) & (b <= 11))) & planes
        background = (((a <= 7) & (b >= 1) & (b <= 12)) |
                      ((a >= 2) & (a <= 11) & (b >= 5) & (b <= 13))) & ~mask & planes
        expected = np.nansum(raw[mask], axis=0)
        sliced = np.where(mask, raw[..., 0], np.nan)[1:10, 3:12, 4:14]
        for order in permutations(range(3)):
            with self.subTest(order=order):
                data = raw.transpose(*order, 3)
                coords = {k: (np.arange(n, dtype=float)**2)[::-1]
                          for k, n in zip((*keys, "delay"), data.shape)}
                source = Snapshot(data, coords, (0, 0), True)
                first, second, last = (keys[order.index(i)] for i in range(3))
                options = dict(roi_axes=[first, second], boxes=boxes, ranges={last: [4, 13]})
                scan = measure(source, dict(options, operation="scan"))
                np.testing.assert_allclose(scan.values, expected)
                profile = measure(source, dict(options, operation="profile", axis=last, border=2))
                np.testing.assert_allclose(profile.values, np.nansum(sliced, axis=(0, 1)))
                stats = profile.summary["background"]
                self.assertEqual(stats["valid"], int(background.sum()))
                self.assertAlmostEqual(stats["total"], np.sum(raw[..., 0][background]))
                projected = measure(source, dict(options, operation="map", axis=last))
                total = np.nansum(sliced, axis=2)
                total[np.isnan(sliced).all(axis=2)] = np.nan
                np.testing.assert_allclose(projected.values, total if order.index(0) < order.index(1) else total.T)
                trough = measure(source, dict(options, operation="peaks", axis=last, extrema="min"))
                point = trough.summary["candidates"][0]["points"][0]
                i, j = np.unravel_index(np.nanargmin(total), total.shape)
                self.assertEqual(point["indices"], {first: i+1, second: j+3})

    def test_background_is_clipped_to_the_slice_even_for_a_plane_containing_its_normal(self):
        source = replace(snapshot(pair(3)[0]), kind="axis_integral",
                         slice_params=dict(axis_index=2, low=8, up=8))
        stats = measure(source, dict(operation="stats", roi_axes=["E", "X"],
                                     boxes=[[8, 8, 5, 10]], ranges={"Y": [2, 3]}, border=1))
        self.assertEqual(stats.summary["background"]["valid"], 4)
        self.assertAlmostEqual(stats.summary["background"]["total"], source.raw[[4, 11], 2:4, 8, 0].sum())

    def test_same_integrated_probes_different_spatial_truth_and_localization(self):
        for seed in DEVELOPMENT + HOLDOUT:
            first, second = pair(seed)
            for probe in first.probes:
                np.testing.assert_array_equal(first.data[probe].sum((0, 1)), second.data[probe].sum((0, 1)))
            self.assertTrue(np.all(first.reference() > second.reference([first.box])))
            for item in (first, second):
                # A direction reference excludes the brighter, central distractor.
                x, y = item.center
                bounds = {"X": [x-6, x+6], "Y": [y-5, y+5]}
                source = snapshot(item)
                local = measure(source, dict(operation="peaks", layers=list(range(item.edge-1, item.edge+2)),
                                             ranges=bounds, border=2)).summary
                point = local["candidates"][1]["points"][0]["indices"]
                self.assertLessEqual(max(abs(point["X"] - x), abs(point["Y"] - y)), 1)
                self.assertGreater(local["mean"], local["background"]["mean"])
                profile = measure(source, dict(operation="profile", ranges={"X": [x, x], "Y": [y, y]}))
                self.assertLessEqual(abs(profile.summary["peak_index"] - item.edge), 5)
                np.testing.assert_array_equal(profile.values, item.data[x, y, :, 0])
                half = profile.summary["half_max"]
                self.assertLessEqual(half["indices"][0], item.edge)
                self.assertGreaterEqual(half["indices"][1], item.edge)
                self.assertAlmostEqual(half["threshold"] * 2, float(profile.values.max()))
                combined = measure(source, dict(operation="profile", ranges=bounds))
                edge = combined.summary["half_max"]["trace_peak_extremes"][0]["indices"]
                self.assertLessEqual(max(abs(edge["X"]-x), abs(edge["Y"]-y)), 1)
                self.assertEqual(edge["E"], item.edge)

    def test_scan_union_and_physical_windows(self):
        item = pair(7)[0]
        a, b, c, d = item.box
        boxes = [item.box, [a+1, b+1, c, d]]
        calc = measure(snapshot(item), dict(operation="scan", boxes=boxes, ranges={"E": item.window}))
        np.testing.assert_array_equal(calc.values, item.reference(boxes))
        np.testing.assert_array_equal(calc.coordinates, item.coords["delay"])
        ranges = {k: sorted(item.coords[k][[lo, hi]].tolist())
                  for k, lo, hi in (("X", a, b), ("Y", c, d), ("E", *item.window))}
        calc = measure(snapshot(item), dict(operation="scan", ranges=ranges, units="physical"))
        np.testing.assert_array_equal(calc.values, item.reference())

    def test_masks_missing_values_do_not_reuse_first_frame_mask(self):
        item = pair(3)[0]
        source = snapshot(item)
        x, y = item.center
        source.raw[x, y, :, 0] = np.nan
        mask = np.ones(item.data.shape[:3], bool)
        mask[x+1, y:y+2, :] = False
        coords = source.coords
        erase = CropSelection("3d", ("X", "Y", "E"),
                              (coords["X"][x+1],)*2 + (coords["Y"][y+1], coords["Y"][y], -2., 2.),
                              operation="erase")
        params = dict(operation="scan", boxes=[item.box], ranges={"E": item.window})
        result = measure(replace(source, crops=(erase,)), params)
        np.testing.assert_array_equal(result.values, item.reference(mask=mask))
        self.assertGreater(result.counts[1], result.counts[0])
        source.raw[:] = np.nan
        with self.assertRaisesRegex(Rejected, "empty_source"):
            measure(source, params)

    def test_rotation_and_nontime_scan(self):
        item = pair(1009)[0]
        source = replace(snapshot(item), angle=27.)
        boxes = [[15, 30, 12, 28]]
        rotated = np.stack([rotate(frame, 27., axes=(0, 1), reshape=False, order=1)
                            for frame in np.moveaxis(item.data, -1, 0)], axis=-1)
        result = measure(source, dict(operation="scan", boxes=boxes, ranges={"E": item.window}))
        np.testing.assert_allclose(result.values, replace(item, data=rotated).reference(boxes), rtol=1e-6)
        self.assertEqual(result.summary["axis"], "delay")

    def test_reject_static_out_of_range_and_unbounded_scan(self):
        src = snapshot(pair(3)[0])
        for source, args, error in (
            (replace(src, has_scan=False), {}, "no_scan"),
            (src, {}, "invalid_arguments"),
            (src, {"boxes": [[0, 90, 1, 3]], "ranges": {"E": [0, 1]}}, "invalid_arguments"),
            (replace(src, sources={"E": "index"}), {"units": "physical", "ranges": {"E": [0, 1]}},
             "invalid_arguments"),
        ):
            with self.assertRaisesRegex(Rejected, error):
                measure(source, dict(operation="scan", **args))

    def test_missing_and_low_contrast_are_only_candidates(self):
        for opts in (dict(noisy=True), dict(missing=True)):
            item = pair(7, **opts)[0]
            result = measure(snapshot(item), dict(operation="peaks", layers=[1, 4, 7])).summary
            self.assertEqual(len(result["candidates"]), 3)
            self.assertNotIn("label", str(result))

    def test_axis_slice_declaration_drives_measure_while_default_home_matches_baseline(self):
        item = pair(3)[0]
        source = snapshot(item)
        # 默认 kind="home"（slice_params 为空）：主页语义，不裁剪切片法向范围。
        baseline = measure(source, dict(operation="map", axis="E", ranges={"E": [1, 1]}))
        self.assertTrue(baseline.summary["whole_plane"])
        self.assertTrue(baseline.summary["whole_xy"])
        # 页型提供者以 axis_slice 声明轴积分来源；kind 字符串本身不再参与分派。
        axis_source = replace(
            source,
            kind="second_derivative",
            slice_params=dict(axis_index=2, low=1, up=1),
            axis_slice=True,
        )
        sliced = measure(axis_source, dict(operation="map", axis="E", ranges={"E": [1, 1]}))
        self.assertFalse(sliced.summary["whole_plane"])
        self.assertFalse(sliced.summary["whole_xy"])
