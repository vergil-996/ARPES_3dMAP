"""科研计算在源轴序、图像行列序和不同帧的有效集合之间的对照。"""

from dataclasses import replace
import unittest
from unittest.mock import Mock

import numpy as np

from bandscope.builtin.spectral_analysis.contexts import compute_energy_dos_curve, context_from_snapshot
from bandscope.builtin.spectral_analysis.sources import capture_raw_snapshot
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot, ScanAxisSpec
from bandscope.core.crop_model import CropSelection
from bandscope.processing.scientific_analysis import Snapshot, measure, snapshot_in_axis_order


def axis(role, values, unit=""):
    return AxisSpec(role, role, unit, np.asarray(values, dtype=float), True, False)


class SpectralCoordinateTests(unittest.TestCase):
    def test_map_values_and_mask_follow_declared_axes_even_on_square_grids(self):
        for width in (3, 4):
            grid = np.arange(width * 3, dtype=float).reshape(width, 3)
            valid = np.ones_like(grid, dtype=bool)
            grid[0, 1] = 1000
            valid[0, 1] = False
            axes = (axis("X", [5, 3, 0, -1][:width]), axis("E", [20, 8, -10], "meV"))
            for order in ((0, 1), (1, 0)):
                with self.subTest(width=width, order=order):
                    snap = DataSnapshot(
                        DataScope.PAGE_RAW, DataKind.MAP_2D, "s", grid.transpose(order), axes, 1,
                        mask=valid.transpose(order), metadata={"array_axis_order": order},
                    )
                    data, mask = snapshot_in_axis_order(snap)
                    np.testing.assert_array_equal(data, grid)
                    np.testing.assert_array_equal(mask, valid)
                    self.assertFalse(data.flags.writeable)
                    self.assertFalse(mask.flags.writeable)
                    context = context_from_snapshot(snap, {})
                    x, y, label = compute_energy_dos_curve(context)
                    np.testing.assert_array_equal(x, [20, 8, -10])
                    np.testing.assert_array_equal(y, np.sum(grid, where=valid, axis=0))
                    self.assertEqual(label, "Energy (meV)")
            for bad in (replace(snap, metadata={}), replace(snap, mask=np.ones(3, bool)),
                        replace(snap, metadata={"array_axis_order": (1, 1)})):
                with self.assertRaises(ValueError):
                    snapshot_in_axis_order(bad)

    def test_volume_mask_and_unlabelled_energy(self):
        data = np.ones((3, 3, 3))
        data[1, 1, 1] = 1000
        axes = tuple(axis(k, [0, 1, 3]) for k in ("X", "Y", "E"))
        snap = DataSnapshot(DataScope.PAGE_RAW, DataKind.VOLUME_3D, "s", data, axes, 1,
                            mask=data < 1000)
        context = context_from_snapshot(snap, {})
        _, values, label = compute_energy_dos_curve(context)
        np.testing.assert_array_equal(values, [9, 8, 9])
        self.assertEqual(label, "Energy")
        self.assertEqual(data[1, 1, 1], 1000)

    def test_scan_erasure_and_frame_local_missing_values(self):
        raw = np.ones((3, 3, 3, 2))
        axes = tuple(axis(k, [3, 1, 0]) for k in ("X", "Y", "E"))
        scan = ScanAxisSpec("time", "delay", "fs", np.array([-13, 120]), True, 2)
        snap = DataSnapshot(DataScope.SOURCE_RAW, DataKind.VOLUME_4D, "s", raw, axes, 1, scan=scan)
        values, _ = snapshot_in_axis_order(snap)
        coords = {a.role: a.values for a in axes}
        coords["delay"] = scan.values
        source = Snapshot(values, coords, (0, 0), True)
        box = CropSelection("3d", ("X", "Y", "E"), (0, 1, 0, 1, 0, 1))
        for selection, total in ((None, 27), (box, 8), (replace(box, operation="erase"), 19)):
            ranges = {k: [1, 2] if total == 8 else [0, 2] for k in ("X", "Y", "E")}
            frame = replace(source, crops=(selection,) if selection else ())
            measured = measure(frame, {"operation": "scan", "ranges": ranges})
            np.testing.assert_array_equal(measured.values, [total, total])
            np.testing.assert_array_equal(measured.coordinates, scan.values)
        raw[0, 0, 0, 0] = np.nan
        measured = measure(frame, {"operation": "scan", "ranges": ranges})
        np.testing.assert_array_equal(measured.values, [18, 19])

    def test_missing_explicit_source_never_uses_active_source(self):
        data = Mock()
        data.capture_view_data.side_effect = ValueError("gone")
        with self.assertRaises(ValueError):
            capture_raw_snapshot(data, "deleted")
        data.capture_view_data.assert_called_once_with(page_id="deleted", scope="source_raw")
