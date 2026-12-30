"""出版和画布使用相同的轴序与掩膜。"""
import unittest
from dataclasses import replace

import numpy as np

from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.rendering.drawing_geometry import display_map


class DisplayMapOrderTests(unittest.TestCase):
    def test_independent_of_shape_and_repeat_count(self):
        for shape in ((3, 3), (2, 4)):
            with self.subTest(shape=shape):
                array = np.arange(np.prod(shape)).reshape(shape)
                axes = tuple(AxisSpec(r, r, "", np.arange(n), True, True) for r, n in zip("XY", shape))
                raw = DataSnapshot(DataScope.PAGE_RAW, DataKind.MAP_2D, "s", array, axes, 1,
                                   mask=array != 1, metadata={"array_axis_order": (0, 1)})
                image = display_map(raw)
                np.testing.assert_array_equal(image.array, array.T)
                np.testing.assert_array_equal(image.mask, (array != 1).T)
                self.assertEqual(image.metadata["array_axis_order"], (1, 0))
                self.assertIs(display_map(image), image)
                legacy = replace(raw, metadata={"slice": True, "axes_roles": ["X", "Y"]})
                np.testing.assert_array_equal(display_map(legacy).array, image.array)
                marked = replace(image, metadata={**raw.metadata, "image_order": "yx"})
                np.testing.assert_array_equal(display_map(marked).array, image.array)
                with self.assertRaises(ValueError):
                    display_map(replace(raw, metadata={"array_axis_order": [0, 0]}))
                with self.assertRaises(ValueError):
                    display_map(replace(raw, mask=np.ones(1, dtype=bool)))

    def test_legacy_page_transposes_a_slice_without_updating_copied_metadata(self):
        array = np.arange(12).reshape(4, 3)
        axes = tuple(AxisSpec(r, r, "", np.arange(n), True, True) for r, n in zip("XY", array.shape))
        raw = DataSnapshot(DataScope.PAGE_RAW, DataKind.MAP_2D, "s", array, axes, 1,
                           metadata={"array_axis_order": (0, 1), "result_shape": array.shape,
                                     "slice": {"axis": "E", "index": 0}})
        legacy = replace(raw, array=array.T.copy())
        self.assertEqual(raw.metadata["array_axis_order"], (0, 1))
        self.assertEqual(legacy.metadata["array_axis_order"], (1, 0))
        np.testing.assert_array_equal(display_map(legacy).array, array.T)
        np.testing.assert_array_equal(display_map(replace(legacy, array=array)).array, array.T)
        with self.assertRaises(ValueError):
            display_map(replace(legacy, mask=np.ones(array.shape, dtype=bool)))
