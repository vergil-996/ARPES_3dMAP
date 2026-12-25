# -*- coding: utf-8 -*-
"""2.0 切片定位器宿主（SliceLocatorHost）的场景同步、缓存与显隐语义。"""
from __future__ import annotations

import os
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.builtin.canvas.slice_locator_host import SliceLocatorHost
from bandscope.core.axis_interval import AxisSpace
from bandscope.rendering import slice_locator as locator


def _make_scene():
    volume = np.zeros((6, 7, 8), dtype=np.float32)
    volume[1:4, 1:5, 2:6] = 1.0
    small, frame = locator.prepare_locator_volume(volume, max_axis=4)
    coords = np.linspace(-1.0, 1.0, 8)
    space = AxisSpace("E", coords, unit="eV")
    interval = space.as_interval(low=-0.5, up=0.5, locked=False)
    return volume, small, frame, space, interval


class SliceLocatorHostTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_host(self):
        parent = QWidget()
        parent.resize(600, 400)
        parent.show()
        QApplication.processEvents()
        host = SliceLocatorHost(parent)
        self.addCleanup(parent.deleteLater)
        self.addCleanup(host.shutdown)
        return parent, host

    def sync_default(self, host, volume, space, interval, **kwargs):
        return host.sync_scene(
            page_id="page-1",
            axis=2,
            space=space,
            interval=interval,
            volume=volume,
            display=((0.0, 0.5, 1.0), "viridis", "mean"),
            size_px=(148, 148),
            **kwargs,
        )

    def test_sync_scene_builds_widget_scene_and_falls_back_to_parallel_projection(self):
        parent, host = self.make_host()
        volume, _small, _frame, space, interval = _make_scene()
        host.bind_page("page-1")
        self.assertTrue(self.sync_default(host, volume, space, interval))
        widget = host.widget
        self.assertTrue(widget.scene_ready)
        self.assertEqual(widget.axis, 2)
        self.assertEqual(widget.page_key, "page-1")
        self.assertIsNotNone(widget._projection)
        self.assertIsNone(widget._image)
        low, up = widget._slab_range()
        expected = interval.to_indices(space.coords)
        self.assertEqual((int(low), int(up)), tuple(sorted(expected)))
        state = widget.camera_state()
        np.testing.assert_allclose(state["direction"], widget.direction)
        self.assertEqual(state["zoom"], 1.0)

    def test_scoped_volume_keeps_full_domain_geometry_and_global_marker(self):
        from bandscope.core.data_scope import DataScopeDescriptor, ScopedSpatialArray

        _parent, host = self.make_host()
        descriptor = DataScopeDescriptor("roi", (10, 12, 14, 1), (2, 7, 3, 9, 4, 11))
        values = np.zeros((6, 7, 8), dtype=np.float32)
        values[1:4, 1:5, 2:6] = 1.0
        scoped = ScopedSpatialArray(values, descriptor)
        coords = np.linspace(-1.0, 1.0, 14)
        space = AxisSpace("E", coords, unit="eV")
        interval = space.as_interval(low=-0.5, up=0.5, locked=False)
        self.assertTrue(
            self.sync_default(host, scoped, space, interval, data_key="scoped")
        )
        widget = host.widget
        frame = widget._frame
        self.assertEqual(frame.origin_index, (2, 3, 4))
        self.assertEqual(frame.full_shape, (10, 12, 14))
        self.assertTrue(frame.is_cropped)
        low, up = widget._slab_range()
        origin = float(frame.origin_index[2])
        extent = float(frame.extent_index[2])
        expected = tuple(
            min(max(float(value), origin), extent)
            for value in sorted(interval.to_indices(coords))
        )
        self.assertEqual((low, up), expected)
        camera = host._camera(frame, False)
        domain = frame.domain_corners()
        np.testing.assert_allclose(
            camera["focal_point"], (domain.min(axis=0) + domain.max(axis=0)) / 2.0
        )

    def test_collapsed_host_skips_work_and_expanding_requests_resync(self):
        _parent, host = self.make_host()
        volume, _small, _frame, space, interval = _make_scene()
        host.widget.set_collapsed(True)
        events = []
        host.set_resync_callback(lambda: events.append("resync"))
        self.assertFalse(self.sync_default(host, volume, space, interval))
        self.assertTrue(host.widget.collapsed)
        self.assertFalse(host.widget.scene_ready)
        host.widget.set_collapsed(False)
        self.assertEqual(events, ["resync"])
        self.assertTrue(self.sync_default(host, volume, space, interval))
        self.assertTrue(host.widget.scene_ready)

    def test_flip_is_applied_once_to_the_camera(self):
        _parent, host = self.make_host()
        volume, _small, _frame, space, interval = _make_scene()
        initial = host.widget.direction.copy()
        self.assertTrue(self.sync_default(host, volume, space, interval, flip_desired=True))
        flipped = host.widget.direction
        np.testing.assert_allclose(flipped, -initial, atol=1e-12)
        self.assertTrue(self.sync_default(host, volume, space, interval, flip_desired=True))
        np.testing.assert_allclose(host.widget.direction, flipped, atol=1e-12)
        self.assertTrue(self.sync_default(host, volume, space, interval, flip_desired=False))
        np.testing.assert_allclose(host.widget.direction, initial, atol=1e-12)

    def test_preview_mode_uses_stride_and_reuses_volume_cache_by_key(self):
        _parent, host = self.make_host()
        volume, _small, _frame, space, interval = _make_scene()
        with patch(
            "bandscope.builtin.canvas.slice_locator_host.prepare_locator_volume",
            wraps=locator.prepare_locator_volume,
        ) as prepare:
            self.assertTrue(
                self.sync_default(host, volume, space, interval, exact=False, data_key="k1")
            )
            self.assertTrue(
                self.sync_default(host, volume, space, interval, exact=False, data_key="k1")
            )
        self.assertEqual(prepare.call_count, 1)
        self.assertEqual(host._volume_cache["key"][2], "stride")

    def test_forget_page_drops_caches_and_hides_scene(self):
        _parent, host = self.make_host()
        volume, _small, _frame, space, interval = _make_scene()
        host.bind_page("page-1")
        self.assertTrue(self.sync_default(host, volume, space, interval, data_key="k1"))
        self.assertIsNotNone(host._volume_cache)
        host.forget_page("page-1")
        self.assertIsNone(host._volume_cache)
        self.assertFalse(host.widget.scene_ready)

    def test_camera_changes_resync_immediately_or_schedule_when_throttled(self):
        _parent, host = self.make_host()
        volume, _small, _frame, space, interval = _make_scene()
        events = []
        host.set_resync_callback(lambda: events.append("resync"))
        host._last_render = 0.0
        host._on_camera_changed()
        self.assertEqual(events, ["resync"])
        host._last_render = 1e18  # 强制进入节流分支
        host._on_camera_changed()
        self.assertEqual(events, ["resync"])
        self.assertTrue(host._camera_timer.isActive())
        host._on_camera_committed()
        self.assertFalse(host._camera_timer.isActive())
        self.assertEqual(events, ["resync", "resync"])

    def test_missing_display_or_volume_clears_scene(self):
        _parent, host = self.make_host()
        volume, _small, _frame, space, interval = _make_scene()
        self.assertTrue(self.sync_default(host, volume, space, interval))
        self.assertTrue(host.widget.scene_ready)
        self.assertFalse(host.sync_scene(
            page_id="page-1", axis=2, space=space, interval=interval,
            volume=None, display=((0.0, 0.5, 1.0), "viridis", "mean"),
        ))
        self.assertFalse(host.widget.scene_ready)


if __name__ == "__main__":
    unittest.main()
