"""A source becomes a volume by its own roles, coordinates and units, never by shape.

Every source here is synthetic and written to a temporary directory; no case reads an
experimental file, the user's settings or an installed plugin.
"""
import tempfile
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.agent.tools import Rejected
from bandscope.app.volume_source import authorized_volume
from tests.support.view_recipe import control_window

SHAPE = (5, 6, 7)
TEMPERATURES = np.array([2.0, 40.0, 120.0, 300.0])
DELAYS = np.array([-5.0, -2.0, 3.0, 9.0])


def static_source(path, *, units=False, seed=0):
    data = np.random.default_rng(seed).random(SHAPE, dtype=np.float32)
    arrays = dict(sample=data, kx=np.linspace(-1.0, 1.0, SHAPE[0]),
                  ky=np.linspace(2.0, -2.0, SHAPE[1]), E=np.linspace(1.0, -1.0, SHAPE[2]),
                  axis_order=np.asarray(["X", "Y", "E"]), axis_mapping_version=1)
    if units:
        arrays.update(kx_unit=np.asarray(["Å⁻¹"]), ky_unit=np.asarray(["Å⁻¹"]),
                      E_unit=np.asarray(["eV"]))
    np.savez(path, **arrays)
    return data


def scan_source(path, *, seed=1):
    """A three-dimensional file whose third axis is a temperature scan, not time."""
    shape = (SHAPE[0], SHAPE[1], TEMPERATURES.size)
    data = np.random.default_rng(seed).random(shape, dtype=np.float32)
    np.savez(path, sample=data, kx=np.linspace(-1.0, 1.0, shape[0]),
             ky=np.linspace(2.0, -2.0, shape[1]), temperature=TEMPERATURES,
             temperature_unit=np.asarray(["K"]), scan_type=np.asarray(["temperature"]),
             axis_order=np.asarray(["X", "Y", "T"]))
    return data


def four_dimensional_source(path, *, seed=2, units=True):
    shape = (*SHAPE, DELAYS.size)
    data = np.random.default_rng(seed).random(shape, dtype=np.float32)
    arrays = dict(sample=data, kx=np.linspace(-1.0, 1.0, shape[0]),
                  ky=np.linspace(2.0, -2.0, shape[1]), E=np.linspace(1.0, -1.0, shape[2]),
                  time=DELAYS, axis_order=np.asarray(["X", "Y", "E", "T"]),
                  axis_mapping_version=1)
    if units:
        arrays.update(E_unit=np.asarray(["eV"]), time_unit=np.asarray(["fs"]))
    np.savez(path, **arrays)
    return data


def swapped_equal_axes_source(path, *, seed=3):
    """Equal X and Y lengths with the file storing Y first: only roles can tell them apart."""
    shape = (6, 6, SHAPE[2])
    data = np.random.default_rng(seed).random(shape, dtype=np.float32)
    np.savez(path, sample=data, kx=np.linspace(-1.0, 1.0, shape[1]),
             ky=np.linspace(2.0, -2.0, shape[0]), E=np.linspace(1.0, -1.0, shape[2]),
             axis_order=np.asarray(["Y", "X", "E"]))
    return data


class _EmptyCore:
    raw_data = None
    axis_assignment = None


class _SavedSession:
    session_id = "empty-source"
    state = {"core": _EmptyCore()}


class _Manager:
    def get(self, source_id):
        return _SavedSession() if str(source_id) == "empty-source" else None

    def is_active(self, source_id):
        return False

    def is_closing(self, source_id):
        return False


class _Window:
    source_manager = _Manager()


class AuthorizedVolume(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls._tmp = tempfile.TemporaryDirectory(prefix="bandscope-volume-source-")
        cls.addClassCleanup(cls._tmp.cleanup)
        cls.root = Path(cls._tmp.name)

    def setUp(self):
        self.window = control_window()
        self.addCleanup(self.window.close)

    def load(self, path):
        self.assertTrue(self.window.load_data(str(path)))
        self.window.core.source_identity.future.result(timeout=15)
        return self.window.source_manager.active_id

    def test_static_volume_keeps_roles_order_and_coordinates(self):
        path = self.root / "static.npz"
        data = static_source(path)
        self.load(path)
        volume = authorized_volume(self.window, self.window.source_manager.active_id)
        self.assertEqual([axis["role"] for axis in volume["axes"]], ["X", "Y", "E"])
        self.assertEqual(volume["data"].dtype, np.float32)
        np.testing.assert_array_equal(volume["data"], data)
        np.testing.assert_array_equal(volume["axes"][0]["values"], np.linspace(-1.0, 1.0, 5))
        np.testing.assert_array_equal(volume["axes"][1]["values"], np.linspace(2.0, -2.0, 6))
        # A descending energy axis stays descending: it is not sorted or re-spaced.
        np.testing.assert_array_equal(volume["axes"][2]["values"], np.linspace(1.0, -1.0, 7))
        self.assertEqual(volume["ranges"], {"X": [0, 4], "Y": [0, 5], "E": [0, 6]})
        self.assertEqual([axis["source"] for axis in volume["axes"]], ["file", "file", "file"])

    def test_units_come_from_the_source_or_stay_empty(self):
        plain = self.root / "plain.npz"
        static_source(plain)
        self.load(plain)
        volume = authorized_volume(self.window, self.window.source_manager.active_id)
        self.assertEqual([axis["unit"] for axis in volume["axes"]], ["", "", ""])

        with_units = self.root / "units.npz"
        static_source(with_units, units=True)
        self.load(with_units)
        volume = authorized_volume(self.window, self.window.source_manager.active_id)
        self.assertEqual([axis["unit"] for axis in volume["axes"]], ["Å⁻¹", "Å⁻¹", "eV"])

    def test_scan_axis_is_a_temperature_not_a_time(self):
        path = self.root / "temperature.npz"
        data = scan_source(path)
        self.load(path)
        volume = authorized_volume(self.window, self.window.source_manager.active_id)
        self.assertEqual([axis["role"] for axis in volume["axes"]], ["X", "Y", "E", "T"])
        scan = volume["axes"][3]
        np.testing.assert_array_equal(scan["values"], TEMPERATURES)
        self.assertEqual(scan["unit"], "K")
        self.assertEqual(scan["label"], "温度")
        self.assertEqual(volume["data"].shape, (5, 6, 1, 4))
        np.testing.assert_array_equal(volume["data"][:, :, 0, :], data)
        self.assertEqual(volume["axes"][2]["source"], "index")

    def test_four_dimensional_volume_keeps_frame_order(self):
        path = self.root / "four.npz"
        data = four_dimensional_source(path)
        self.load(path)
        volume = authorized_volume(self.window, self.window.source_manager.active_id)
        self.assertEqual([axis["role"] for axis in volume["axes"]], ["X", "Y", "E", "T"])
        np.testing.assert_array_equal(volume["data"], data)
        np.testing.assert_array_equal(volume["axes"][3]["values"], DELAYS)
        self.assertEqual(volume["axes"][3]["unit"], "fs")
        self.assertEqual(volume["axes"][2]["unit"], "eV")
        self.assertEqual(volume["ranges"]["T"], [0, 3])

    def test_swapped_equal_axes_follow_roles_not_shape(self):
        path = self.root / "swapped.npz"
        data = swapped_equal_axes_source(path)
        self.load(path)
        volume = authorized_volume(self.window, self.window.source_manager.active_id)
        self.assertEqual([axis["role"] for axis in volume["axes"]], ["X", "Y", "E"])
        expected = np.transpose(data, (1, 0, 2))
        np.testing.assert_array_equal(volume["data"], expected)
        self.assertFalse(np.array_equal(volume["data"], data))
        np.testing.assert_array_equal(volume["axes"][0]["values"], np.linspace(-1.0, 1.0, 6))
        np.testing.assert_array_equal(volume["axes"][1]["values"], np.linspace(2.0, -2.0, 6))

    def test_explicit_ranges_are_inclusive_and_keep_coordinates(self):
        path = self.root / "ranges.npz"
        data = static_source(path)
        self.load(path)
        volume = authorized_volume(self.window, self.window.source_manager.active_id,
                                   {"X": [1, 3], "E": [2, 4]})
        np.testing.assert_array_equal(volume["data"], data[1:4, :, 2:5])
        np.testing.assert_array_equal(volume["axes"][0]["values"], np.linspace(-1.0, 1.0, 5)[1:4])
        np.testing.assert_array_equal(volume["axes"][2]["values"], np.linspace(1.0, -1.0, 7)[2:5])
        self.assertEqual(volume["ranges"], {"X": [1, 3], "Y": [0, 5], "E": [2, 4]})

    def test_range_on_the_scan_axis_keeps_its_order(self):
        path = self.root / "four.npz"
        four_dimensional_source(path)
        self.load(path)
        volume = authorized_volume(self.window, self.window.source_manager.active_id,
                                   {"T": [1, 2]})
        self.assertEqual(volume["data"].shape, (5, 6, 7, 2))
        np.testing.assert_array_equal(volume["axes"][3]["values"], DELAYS[1:3])

    def test_invalid_ranges_are_rejected(self):
        path = self.root / "invalid.npz"
        static_source(path)
        self.load(path)
        source_id = self.window.source_manager.active_id
        cases = [
            ({"Z": [0, 1]}, "unknown_role"),
            ({"X": [0, 5]}, "out_of_bounds"),
            ({"X": [-1, 2]}, "out_of_bounds"),
            ({"X": [3, 1]}, "reversed"),
            ({"X": ["0", 1]}, "not_an_index"),
            ({"X": [0, 1.0]}, "not_an_index"),
            ({"X": [True, 1]}, "not_an_index"),
            ({"X": [0]}, "not_two_values"),
        ]
        for ranges, reason in cases:
            with self.subTest(ranges=ranges):
                with self.assertRaises(Rejected) as caught:
                    authorized_volume(self.window, source_id, ranges)
                self.assertEqual(caught.exception.code, "invalid_range")
                self.assertEqual(caught.exception.details.get("reason"), reason)
        with self.assertRaises(Rejected) as caught:
            authorized_volume(self.window, source_id, [0, 1])
        self.assertEqual(caught.exception.code, "invalid_range")

    def test_unknown_and_empty_sources_are_rejected(self):
        path = self.root / "known.npz"
        static_source(path)
        source_id = self.load(path)
        with self.assertRaises(Rejected) as caught:
            authorized_volume(self.window, "no-such-source")
        self.assertEqual(caught.exception.code, "source_not_found")
        self.assertNotEqual(source_id, "no-such-source")
        with self.assertRaises(Rejected) as caught:
            authorized_volume(_Window(), "empty-source")
        self.assertEqual(caught.exception.code, "source_unavailable")

    def test_reading_another_source_changes_nothing(self):
        first = self.root / "first.npz"
        second = self.root / "second.npz"
        first_data = static_source(first, seed=4)
        second_data = static_source(second, seed=5)
        first_id = self.load(first)
        second_id = self.load(second)
        manager = self.window.source_manager
        page_before = self.window.left_workspace.current_page_id
        pages_before = {source_id: tuple(manager.get(source_id).page_ids)
                        for source_id in manager.session_ids()}
        active_core = self.window.core
        first_state = dict(manager.get(first_id).state)

        volume = authorized_volume(self.window, first_id)
        self.assertEqual(manager.active_id, second_id)
        self.assertEqual(self.window.left_workspace.current_page_id, page_before)
        self.assertIs(self.window.core, active_core)
        self.assertIs(manager.get(first_id).state["core"], first_state["core"])
        self.assertEqual({source_id: tuple(manager.get(source_id).page_ids)
                          for source_id in manager.session_ids()}, pages_before)
        np.testing.assert_array_equal(volume["data"], first_data)
        np.testing.assert_array_equal(first_state["core"].raw_data[..., 0], first_data)
        np.testing.assert_array_equal(active_core.raw_data[..., 0], second_data)
        self.assertFalse(volume["data"].flags.writeable)


if __name__ == "__main__":
    unittest.main()
