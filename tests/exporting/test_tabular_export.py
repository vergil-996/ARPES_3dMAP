# -*- coding: utf-8 -*-
"""零 Qt 的数据／表格写出：原子落盘与显式主坐标键。"""
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

import numpy as np
from scipy.io import loadmat

from bandscope.exporting import tabular_export


def _scan_payload():
    """非时间扫描轴、恰好 2 个扫描点：三根长度 2 的候选轴。"""
    return {
        "intensity": np.asarray([3.0, 5.0]),
        "scan_coordinates": np.asarray([300.0, 320.0]),
        "scan_type": np.asarray(["temperature"]),
        "scan_name": np.asarray(["温度"]),
        "scan_unit": np.asarray(["K"]),
        "scan_range": np.asarray([280.0, 340.0]),
        "scan_indices": np.asarray([0, 1], dtype=np.int32),
    }


class AtomicWriteTests(unittest.TestCase):
    def test_all_formats_round_trip(self):
        data = {
            "E": np.asarray([-1.0, 0.0, 1.0]),
            "intensity": np.asarray([2.0, np.nan, 8.0]),
        }
        with tempfile.TemporaryDirectory() as tmp:
            mat_path = os.path.join(tmp, "curve.mat")
            npz_path = os.path.join(tmp, "curve.npz")
            csv_path = os.path.join(tmp, "curve.csv")
            txt_path = os.path.join(tmp, "curve.txt")
            for path in (mat_path, npz_path, csv_path, txt_path):
                tabular_export.save_dict_to_path(path, data, primary_x_key="E")

            loaded = loadmat(mat_path)
            np.testing.assert_allclose(loaded["E"].reshape(-1), [-1.0, 0.0, 1.0])
            with np.load(npz_path) as exported:
                np.testing.assert_allclose(exported["intensity"][1], np.nan)
            with open(csv_path, encoding="utf-8") as handle:
                self.assertEqual(handle.read().splitlines()[0], "E,intensity")
            with open(txt_path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
            self.assertTrue(any(line.startswith("# E") for line in lines))
            # 不残留临时文件
            self.assertEqual(
                sorted(os.listdir(tmp)), ["curve.csv", "curve.mat", "curve.npz", "curve.txt"]
            )

    def test_failed_binary_write_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "curve.mat")
            with open(path, "wb") as handle:
                handle.write(b"OLD-CONTENT")
            with mock.patch.object(
                tabular_export, "savemat", side_effect=RuntimeError("boom")
            ):
                with self.assertRaises(RuntimeError):
                    tabular_export.save_dict_to_path(path, {"E": np.arange(3.0)})
            with open(path, "rb") as handle:
                self.assertEqual(handle.read(), b"OLD-CONTENT")
            self.assertEqual(os.listdir(tmp), ["curve.mat"])

    def test_failed_text_write_keeps_old_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "curve.csv")
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("OLD")
            with mock.patch.object(
                tabular_export.os, "replace", side_effect=OSError("boom")
            ):
                with self.assertRaises(OSError):
                    tabular_export.save_dict_to_path(
                        path, {"E": np.arange(3.0), "intensity": np.ones(3)}
                    )
            with open(path, encoding="utf-8") as handle:
                self.assertEqual(handle.read(), "OLD")
            self.assertEqual(os.listdir(tmp), ["curve.csv"])


class PrimaryAxisKeyTests(unittest.TestCase):
    def test_two_point_scan_writes_scan_coordinates(self):
        payload = _scan_payload()
        with tempfile.TemporaryDirectory() as tmp:
            for name in ("scan.csv", "scan.txt"):
                path = os.path.join(tmp, name)
                tabular_export.save_dict_to_path(
                    path, payload, primary_x_key="scan_coordinates"
                )
                with open(path, encoding="utf-8") as handle:
                    lines = handle.read().splitlines()
                if name.endswith(".csv"):
                    self.assertEqual(lines[0], "scan_coordinates,intensity")
                    rows = lines[1:]
                    separator = ","
                else:
                    header = [line for line in lines if line.startswith("#")][-1]
                    self.assertEqual(header, "# scan_coordinates\tintensity")
                    rows = [line for line in lines if not line.startswith("#")]
                    separator = "\t"
                # 首列必须是扫描坐标本身，不是 scan_range 或 scan_indices
                self.assertEqual(
                    [row.split(separator)[0] for row in rows], ["300", "320"]
                )

    def test_explicit_key_must_match_length_or_falls_back(self):
        payload = _scan_payload()
        payload["other"] = np.asarray([1.0, 2.0, 3.0])
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "scan.csv")
            tabular_export.save_dict_to_path(path, payload, primary_x_key="other")
            with open(path, encoding="utf-8") as handle:
                header = handle.read().splitlines()[0]
        self.assertEqual(header, "scan_coordinates,intensity")

    def test_curve_data_is_never_used_as_the_axis(self):
        payload = {"intensity": np.asarray([1.0, 2.0])}
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "curve.csv")
            tabular_export.save_dict_to_path(path, payload)
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        self.assertEqual(lines[0], "index,intensity")
        self.assertEqual(lines[1], "0,1")

    def test_matrix_axis_matching_still_works(self):
        payload = {
            "k": np.asarray([0.0, 1.0]),
            "E": np.asarray([-0.5, 0.0, 0.5]),
            "intensity": np.arange(6, dtype=np.float32).reshape(2, 3),
        }
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "map.csv")
            tabular_export.save_dict_to_path(path, payload)
            with open(path, encoding="utf-8") as handle:
                lines = handle.read().splitlines()
        self.assertTrue(lines[0].startswith("k / E"))
        self.assertEqual(lines[2].split(",")[2], "4")

    def test_sanitize_save_path_maps_filters(self):
        self.assertEqual(
            tabular_export.sanitize_save_path("slice_dos.mat", "Text Files (*.txt)"),
            "slice_dos.txt",
        )
        self.assertEqual(
            tabular_export.sanitize_save_path("figure.png", "Adobe Illustrator (*.ai)"),
            "figure.ai",
        )


class NoQtTests(unittest.TestCase):
    def test_module_does_not_import_qt_or_vtk(self):
        code = (
            "import sys; import bandscope.exporting.tabular_export; "
            "assert 'PyQt5' not in sys.modules and 'vtk' not in sys.modules, "
            "sorted(m for m in sys.modules if m.startswith(('PyQt5','vtk')))"
        )
        result = subprocess.run(
            [sys.executable, "-c", code], capture_output=True, text=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
