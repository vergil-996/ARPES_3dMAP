"""A volume result is saved as its own file and reopened as a separate source.

Every case uses small synthetic arrays written to a temporary directory. The host opens
files through its normal loading entry; no case reads an experimental file, needs the
user's settings or trusts an installed plugin.
"""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent.tools import Rejected
from bandscope.app.volume_results import reopen, save_and_open
from tests.support.view_recipe import control_window

ANALYSIS = {"plugin_id": "lifetime", "plugin_version": "1.2.0",
            "params": {"low": 2, "high": 9}, "title": "按时间序列拟合寿命"}


def make_result(roles=("X", "Y", "E"), shape=(5, 6, 7), *, seed=0, missing=False):
    data = np.random.default_rng(seed).random(shape, dtype=np.float32)
    if missing:
        data[1, 2, 3] = np.nan
    coordinates = {
        "X": np.linspace(-1.0, 1.0, shape[0]),
        "Y": np.linspace(2.0, -2.0, shape[1]),
        "E": np.linspace(1.0, -1.0, shape[2]),
        "T": np.array([2.0, 40.0, 120.0, 300.0])[:shape[3] if len(shape) > 3 else 0],
    }
    units = {"X": "Å⁻¹", "Y": "Å⁻¹", "E": "eV", "T": "K"}
    labels = {"X": "Kx", "Y": "Ky", "E": "E", "T": "温度"}
    return {
        "name": "寿命图",
        "kind": "volume_4d" if len(roles) == 4 else "volume_3d",
        "label": "寿命",
        "unit": "ps",
        "axes": [{"role": role, "values": coordinates[role].copy(),
                  "unit": units[role], "label": labels[role]} for role in roles],
        "data": data,
        "summary": {"finite": int(np.isfinite(data).sum()), "total": int(data.size)},
    }


class _Stopped:
    def check(self):
        raise Rejected("task_stopped", executed=None)


class SavedVolume(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-volume-results-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)
        source = cls.root / "origin.npz"
        data = np.random.default_rng(9).random((5, 6, 7, 2), dtype=np.float32)
        np.savez(source, sample=data, kx=np.linspace(-1.0, 1.0, 5),
                 ky=np.linspace(2.0, -2.0, 6), E=np.linspace(1.0, -1.0, 7),
                 time=np.array([-1.0, 4.0]), axis_order=np.asarray(["X", "Y", "E", "T"]))
        cls.source = source

    def setUp(self):
        self.window = w = control_window()
        self.addCleanup(w.close)
        self.assertTrue(w.load_data(str(self.source)))
        w.core.source_identity.future.result(timeout=15)
        self.origin_id = w.source_manager.active_id
        self.origin_core = w.core
        self.origin_pages = tuple(w.source_manager.get(self.origin_id).page_ids)
        self.origin_data = np.array(w.core.raw_data)
        self.analysis = dict(ANALYSIS, source_id=self.origin_id)
        self.out = self.root / self._testMethodName
        self.out.mkdir()

    def sources(self):
        return list(self.window.source_manager.session_ids())

    def assert_origin_untouched(self):
        manager = self.window.source_manager
        self.assertEqual(tuple(manager.get(self.origin_id).page_ids), self.origin_pages)
        self.assertIs(manager.get(self.origin_id).state["core"], self.origin_core)
        np.testing.assert_array_equal(self.origin_core.raw_data, self.origin_data)

    def test_saves_opens_and_leaves_the_origin_alone(self):
        result = make_result()
        opened = save_and_open(self.window, result, directory=self.out,
                               filename="volume.npz", analysis=self.analysis)
        self.window.core.source_identity.future.result(timeout=15)
        path = self.out / "volume.npz"
        self.assertEqual(opened["path"], str(path))
        self.assertTrue(path.is_file())
        self.assertNotEqual(opened["source_id"], self.origin_id)
        self.assertIn(opened["source_id"], self.sources())
        self.assertIn(opened["page_id"],
                      self.window.source_manager.get(opened["source_id"]).page_ids)
        self.assert_origin_untouched()
        np.testing.assert_array_equal(self.window.core.raw_data[..., 0], result["data"])
        reopened = opened["reopened"]
        self.assertTrue(reopened["values_equal"])
        self.assertTrue(reopened["slice_equal"])
        self.assertEqual(reopened["roles"], ["X", "Y", "E"])
        self.assertEqual([axis["unit"] for axis in reopened["axes"]], ["Å⁻¹", "Å⁻¹", "eV"])

    def test_metadata_is_readable_from_the_file(self):
        result = make_result()
        opened = save_and_open(self.window, result, directory=self.out,
                               filename="volume.npz", analysis=self.analysis)
        self.window.core.source_identity.future.result(timeout=15)
        with np.load(opened["path"], allow_pickle=False) as archive:
            self.assertEqual(str(archive["plugin_id"][0]), "lifetime")
            self.assertEqual(str(archive["plugin_version"][0]), "1.2.0")
            self.assertEqual(json.loads(str(archive["analysis_params"][0])),
                             {"high": 9, "low": 2})
            self.assertEqual(str(archive["origin_source_id"][0]), self.origin_id)
            self.assertEqual([str(item) for item in archive["axis_order"]], ["X", "Y", "E"])
            self.assertEqual(str(archive["quantity"][0]), "寿命")
            self.assertEqual(str(archive["quantity_unit"][0]), "ps")
            self.assertEqual(str(archive["created_at"][0])[:2], "20")
            self.assertNotIn("valid_mask", archive.files)
            np.testing.assert_array_equal(archive["E"], result["axes"][2]["values"])
            self.assertEqual(str(archive["E_unit"][0]), "eV")

    def test_four_dimensional_volume_keeps_frame_order_and_units(self):
        result = make_result(("X", "Y", "E", "T"), (5, 6, 7, 4), seed=1)
        opened = save_and_open(self.window, result, directory=self.out,
                               filename="frames.npz", analysis=self.analysis)
        self.window.core.source_identity.future.result(timeout=15)
        core = self.window.core
        np.testing.assert_array_equal(core.raw_data, result["data"])
        np.testing.assert_array_equal(core.coords["delay"], result["axes"][3]["values"])
        self.assertEqual(core.coord_units["delay"], "K")
        self.assertEqual(core.scan_name, "温度")
        self.assertEqual(core.scan_kind, "custom")
        self.assertTrue(opened["reopened"]["scan_equal"])
        self.assertEqual(opened["reopened"]["roles"], ["X", "Y", "E", "T"])

    def test_missing_points_stay_missing_and_are_declared(self):
        result = make_result(missing=True)
        opened = save_and_open(self.window, result, directory=self.out,
                               filename="missing.npz", analysis=self.analysis)
        self.window.core.source_identity.future.result(timeout=15)
        index = int(np.ravel_multi_index((1, 2, 3), result["data"].shape))
        with np.load(opened["path"], allow_pickle=False) as archive:
            mask = np.asarray(archive["valid_mask"])
            self.assertEqual(mask.size, result["data"].size)
            self.assertEqual(int(mask[index]), 0)
            self.assertEqual(int(mask.sum()), mask.size - 1)
            self.assertTrue(np.isnan(archive["sample"][1, 2, 3]))
        actual = self.window.core.raw_data[..., 0]
        np.testing.assert_array_equal(np.isnan(actual), np.isnan(result["data"]))
        self.assertTrue(opened["reopened"]["missing_equal"])

    def test_existing_file_is_neither_overwritten_nor_registered(self):
        target = self.out / "volume.npz"
        target.write_bytes(b"keep me")
        before = self.sources()
        with self.assertRaises(Rejected) as caught:
            save_and_open(self.window, make_result(), directory=self.out,
                          filename="volume.npz", analysis=self.analysis)
        self.assertEqual(caught.exception.code, "exists")
        self.assertEqual(target.read_bytes(), b"keep me")
        self.assertEqual(self.sources(), before)
        self.assertEqual([item.name for item in self.out.iterdir()], ["volume.npz"])

    def test_result_shape_must_match_its_axes(self):
        result = make_result()
        result["data"] = result["data"][:, :, :6]
        before = self.sources()
        with self.assertRaises(Rejected) as caught:
            save_and_open(self.window, result, directory=self.out,
                          filename="volume.npz", analysis=self.analysis)
        self.assertEqual(caught.exception.code, "invalid_result")
        self.assertEqual(caught.exception.details.get("field"), "data")
        self.assertEqual(self.sources(), before)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_coordinates_must_be_finite_and_monotonic(self):
        for values, reason in (
                (np.array([0.0, 2.0, 1.0, 4.0, 5.0]), "not_monotonic"),
                (np.array([0.0, 1.0, np.nan, 3.0, 4.0]), "not_finite")):
            result = make_result()
            result["axes"][0]["values"] = values
            before = self.sources()
            with self.assertRaises(Rejected) as caught:
                save_and_open(self.window, result, directory=self.out,
                              filename="volume.npz", analysis=self.analysis)
            self.assertEqual(caught.exception.code, "invalid_result")
            self.assertEqual(caught.exception.details.get("reason"), reason)
            self.assertEqual(self.sources(), before)
            self.assertEqual(list(self.out.iterdir()), [])

    def test_disk_full_leaves_no_file_and_no_source(self):
        before = self.sources()
        with patch("bandscope.app.volume_results.np.savez",
                   side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(Rejected) as caught:
                save_and_open(self.window, make_result(), directory=self.out,
                              filename="volume.npz", analysis=self.analysis)
        self.assertEqual(caught.exception.code, "disk_full")
        self.assertEqual(self.sources(), before)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_cancelled_task_leaves_no_file_and_no_source(self):
        before = self.sources()
        with self.assertRaises(Rejected) as caught:
            save_and_open(self.window, make_result(), directory=self.out,
                          filename="volume.npz", analysis=self.analysis, task=_Stopped())
        self.assertEqual(caught.exception.code, "task_stopped")
        self.assertEqual(self.sources(), before)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_open_failure_keeps_the_file_and_reopen_retries(self):
        before = self.sources()
        with patch.object(self.window, "load_data", return_value=False):
            with self.assertRaises(Rejected) as caught:
                save_and_open(self.window, make_result(), directory=self.out,
                              filename="volume.npz", analysis=self.analysis)
        self.assertEqual(caught.exception.code, "open_failed")
        path = self.out / "volume.npz"
        self.assertEqual(caught.exception.details.get("path"), str(path))
        self.assertTrue(path.is_file())
        self.assertEqual(self.sources(), before)

        opened = reopen(self.window, path)
        self.window.core.source_identity.future.result(timeout=15)
        self.assertNotEqual(opened["source_id"], self.origin_id)
        self.assertIn(opened["source_id"], self.sources())
        np.testing.assert_array_equal(self.window.core.raw_data[..., 0],
                                      make_result()["data"])
        self.assertTrue(opened["reopened"]["coordinates_equal"])

    def test_host_reading_another_volume_is_a_mismatch(self):
        first = save_and_open(self.window, make_result(seed=1), directory=self.out,
                              filename="first.npz", analysis=self.analysis)
        second = save_and_open(self.window, make_result(seed=2), directory=self.out,
                               filename="second.npz", analysis=self.analysis)
        self.window.core.source_identity.future.result(timeout=15)
        original = type(self.window).load_data
        with patch.object(self.window, "load_data",
                          side_effect=lambda _path: original(self.window, second["path"])):
            with self.assertRaises(Rejected) as caught:
                reopen(self.window, first["path"])
        self.assertEqual(caught.exception.code, "reopen_mismatch")
        self.assertEqual(caught.exception.details.get("path"), first["path"])
        self.assertTrue(Path(first["path"]).is_file())

    def test_filenames_must_be_simple_npz_names(self):
        before = self.sources()
        for filename in ("sub/volume.npz", "sub\\volume.npz", "volume.txt", "", ".npz",
                         "../volume.npz"):
            with self.subTest(filename=filename):
                with self.assertRaises(Rejected) as caught:
                    save_and_open(self.window, make_result(), directory=self.out,
                                  filename=filename, analysis=self.analysis)
                self.assertEqual(caught.exception.code, "invalid_filename")
        self.assertEqual(self.sources(), before)
        self.assertEqual(list(self.out.iterdir()), [])

    def test_reopen_rejects_a_file_that_is_not_a_volume(self):
        broken = self.out / "broken.npz"
        np.savez(broken, sample=np.zeros((2, 2)), notes=np.asarray(["x"]))
        with self.assertRaises(Rejected) as caught:
            reopen(self.window, broken)
        self.assertEqual(caught.exception.code, "invalid_file")
        with self.assertRaises(Rejected) as caught:
            reopen(self.window, self.out / "missing.npz")
        self.assertEqual(caught.exception.code, "invalid_file")


if __name__ == "__main__":
    unittest.main()
