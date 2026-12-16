# -*- coding: utf-8 -*-
"""builtin.crop_selection 几何纯函数：等价覆盖旧 ui.interactive_crop_box 的缩放/平移/手柄/标签。"""
from __future__ import annotations

import unittest

from bandscope.builtin.crop_selection.geometry import (
    BOX_CLICK_SLOP_PX,
    HANDLE_NAMES_2D,
    HANDLE_NAMES_3D,
    handle_cursor,
    handle_layout,
    label_position,
    move_bounds,
    resize_bounds,
)


class CropGeometryTests(unittest.TestCase):
    def test_click_slop_matches_legacy_pixel_threshold(self):
        self.assertEqual(BOX_CLICK_SLOP_PX, 4.0)

    def test_each_corner_and_edge_resizes_existing_box(self):
        gestures = [
            ("x0y0", (1, 2), (1, 8, 2, 7)),
            ("x1y0", (9, 2), (2, 9, 2, 7)),
            ("x1y1", (9, 8), (2, 9, 3, 8)),
            ("x0y1", (1, 8), (1, 8, 3, 8)),
            ("x0", (1, 5), (1, 8, 3, 7)),
            ("y0", (5, 2), (2, 8, 2, 7)),
            ("x1", (9, 5), (2, 9, 3, 7)),
            ("y1", (5, 8), (2, 8, 3, 8)),
        ]
        for handle, data, expected in gestures:
            with self.subTest(handle=handle):
                self.assertEqual(
                    resize_bounds((2, 8, 3, 7), handle, data, "2d"), expected
                )

    def test_crossing_opposite_edge_sorts_bounds(self):
        crossed = resize_bounds((2, 8, 3, 7), "x0", (9, 5), "2d")
        self.assertEqual(crossed, (8, 9, 3, 7))
        self.assertEqual(resize_bounds(crossed, "x0y0", (7, 2), "2d"), (7, 9, 2, 7))

    def test_interior_translation_limits_preserve_size(self):
        limits = ((0.0, 10.0), (0.0, 10.0))
        cases = [
            ((1, 1), (3, 9, 4, 8)),
            ((6, 6), (4, 10, 6, 10)),
            ((-4, -4), (0, 6, 0, 4)),
            ((10, 10), (4, 10, 6, 10)),
        ]
        for delta, expected in cases:
            with self.subTest(delta=delta):
                self.assertEqual(
                    move_bounds((2, 8, 3, 7), delta, "2d", limits=limits), expected
                )

    def test_numeric_overflow_is_preserved_and_moves_within_overflow(self):
        self.assertEqual(
            resize_bounds((-2, 8, -3, 7), "x1y1", (6, 6), "2d"), (-2, 6, -3, 6)
        )
        # 已越界框只能在「不扩大越界」的区间内平移。
        self.assertEqual(
            move_bounds((-2, 8, -3, 7), (10, 10), "2d", limits=((0, 10), (0, 10))),
            (0, 10, 0, 10),
        )
        self.assertEqual(
            move_bounds((-2, 8, -3, 7), (0, 5), "2d", limits=((0, 10), (0, 10))),
            (-2, 8, 0, 10),
        )

    def test_3d_handles_resize_box_faces(self):
        bounds = (1, 2, 3, 4, 5, 6)
        self.assertEqual(
            resize_bounds(bounds, "x0", (0.5, 3.5, 5.5), "3d"), (0.5, 2, 3, 4, 5, 6)
        )
        self.assertEqual(
            resize_bounds(bounds, "y1", (1.5, 4.5, 5.5), "3d"), (1, 2, 3, 4.5, 5, 6)
        )
        self.assertEqual(
            resize_bounds(bounds, "e1", (1.5, 3.5, 7.0), "3d"), (1, 2, 3, 4, 5, 7.0)
        )
        self.assertIsNone(resize_bounds(bounds, "c", (1.5, 3.5, 5.5), "3d"))
        self.assertEqual(handle_layout(bounds, "3d")["c"], (1.5, 3.5, 5.5))
        self.assertEqual(set(handle_layout(bounds, "3d")), set(HANDLE_NAMES_3D))

    def test_handle_layout_2d_has_nine_named_handles(self):
        layout = handle_layout((2, 8, 3, 7), "2d")
        self.assertEqual(tuple(layout), HANDLE_NAMES_2D)
        self.assertEqual(layout["x0y0"], (2.0, 3.0))
        self.assertEqual(layout["x1y1"], (8.0, 7.0))
        self.assertEqual(layout["c"], (5.0, 5.0))
        self.assertEqual(layout["x0"], (2.0, 5.0))
        self.assertEqual(layout["y1"], (5.0, 7.0))

    def test_handle_cursor_matches_handle_orientation(self):
        self.assertEqual(handle_cursor("c"), "size_all")
        self.assertEqual(handle_cursor("x0y0"), "size_fdiag")
        self.assertEqual(handle_cursor("x1y1"), "size_fdiag")
        self.assertEqual(handle_cursor("x1y0"), "size_bdiag")
        self.assertEqual(handle_cursor("x0y1"), "size_bdiag")
        self.assertEqual(handle_cursor("x0"), "size_horizontal")
        self.assertEqual(handle_cursor("y1"), "size_vertical")

    def test_label_position_2d_and_3d_place_label_at_far_corner(self):
        self.assertEqual(label_position((2, 8, 3, 7), "2d"), (2.0, 7.0))
        x, y, e = label_position((1, 2, 3, 4, 5, 6), "3d")
        self.assertAlmostEqual(x, 2.0 + 0.03, places=9)
        self.assertAlmostEqual(y, 4.0 + 0.03, places=9)
        self.assertAlmostEqual(e, 6.0 + 0.03, places=9)


if __name__ == "__main__":
    unittest.main()
