"""Scan-frame selection shared by one-off volume computation."""
import unittest

import numpy as np

from bandscope.agent.tools import Rejected
from bandscope.app.agent_volume import select_frames


def make_volume(shape=(2, 3, 4, 5)):
    data = np.arange(np.prod(shape), dtype=np.float64).reshape(shape)
    roles = ("X", "Y", "E", "T")
    labels = ("kx", "ky", "E", "T")
    axes = []
    for index, (role, label) in enumerate(zip(roles[:len(shape)], labels[:len(shape)])):
        values = np.linspace(index, index + 1, shape[index])
        axes.append({"role": role, "label": label, "unit": "", "values": values})
    return {"data": data, "axes": axes}


class SelectFramesTests(unittest.TestCase):
    def test_without_a_scan_axis_returns_the_volume_unchanged(self):
        volume = make_volume((2, 3, 4))
        selected, reference = select_frames(volume)
        self.assertIs(selected, volume)
        self.assertIsNone(reference)
        with self.assertRaises(Rejected) as caught:
            select_frames(volume, [0])
        self.assertEqual((caught.exception.code, caught.exception.details),
                         ("invalid_range", {"role": "T", "reason": "no_scan_axis"}))
        with self.assertRaises(Rejected):
            select_frames(volume, None, [0])

    def test_frames_keep_approved_order_and_source_coordinates(self):
        volume = make_volume()
        data = volume["data"]
        selected, reference = select_frames(volume, [3, 0], [1, 4])
        np.testing.assert_array_equal(selected["data"], data[..., [3, 0]])
        axes = {axis["role"]: axis for axis in selected["axes"]}
        np.testing.assert_array_equal(axes["T"]["values"],
                                      volume["axes"][3]["values"][[3, 0]])
        np.testing.assert_array_equal(axes["X"]["values"], volume["axes"][0]["values"])
        self.assertEqual(selected["axes"][0], volume["axes"][0])
        self.assertEqual(selected["axes"][1], volume["axes"][1])
        self.assertEqual(selected["axes"][2], volume["axes"][2])
        np.testing.assert_array_equal(reference["data"], data[..., [1, 4]])
        np.testing.assert_array_equal(reference["values"],
                                      volume["axes"][3]["values"][[1, 4]])
        # The original volume is left untouched.
        np.testing.assert_array_equal(volume["data"], data)
        self.assertEqual(len(volume["axes"][3]["values"]), 5)

    def test_default_selection_keeps_every_frame(self):
        volume = make_volume()
        selected, reference = select_frames(volume, None, None)
        np.testing.assert_array_equal(selected["data"], volume["data"])
        np.testing.assert_array_equal(selected["axes"][3]["values"],
                                      volume["axes"][3]["values"])
        self.assertIsNone(reference)

    def test_invalid_frame_lists_are_rejected_for_both_roles(self):
        volume = make_volume()
        bad = ([], [0, 0], [5], [-1], [True], [0.0], "0", 1)
        for selection in bad:
            for role, args in (("T", (selection, None)), ("R", (None, selection))):
                with self.subTest(role=role, selection=selection):
                    with self.assertRaises(Rejected) as caught:
                        select_frames(volume, *args)
                    self.assertEqual(caught.exception.code, "invalid_range")
                    self.assertEqual(caught.exception.details, {"role": role, "reason": "frames"})


if __name__ == "__main__":
    unittest.main()
