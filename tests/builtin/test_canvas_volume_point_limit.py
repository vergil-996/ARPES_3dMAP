# -*- coding: utf-8 -*-
"""画布体数据事件抽样点数：per-plugin 可选请求与默认 60000。"""
from __future__ import annotations

import os
import unittest
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np

from bandscope.builtin.canvas import volume_events as volume_events_module
from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.volume_events import VolumeRenderState
from bandscope.contracts.services import CORE_CANVAS
from tests.builtin.test_canvas_helpers import ensure_app, install_harness_extension_owners
from tests.support.plugin2_harness import HarnessKernel


class _PubCtx:
    def __init__(self):
        self.events = []

    def publish(self, topic, payload):
        self.events.append((topic, dict(payload)))

    def get_service(self, service_id, required=False):
        return None


class VolumeEventPointLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.publisher = self.canvas._volume_events
        self.publisher._ctx = _PubCtx()
        self.addCleanup(self.kernel.shutdown)
        self.data = np.arange(60, dtype=np.float32).reshape(4, 3, 5) + 1.0
        self.state = VolumeRenderState(
            view_id="v1",
            page_id="p1",
            page_title="probe",
            source_id="src",
            data=self.data,
            shape=(4, 3, 5),
            full_shape=(4, 3, 5),
            bounds=(0, 3, 0, 2, 0, 4),
            spatial_valid_mask=None,
            origin=(-0.5, -0.5, -0.5),
            spacing=(1.0 / 3.0, 0.5, 0.25),
            level_info=None,
        )

    def test_default_is_60000_and_registered_limit_controls_sampling(self):
        self.assertIsNone(self.canvas.volume_event_point_limit())
        self.assertEqual(self.publisher._target_point_count(), 60000)

        self.canvas.set_volume_event_point_limit("voxel_swarm_intro", 12000)
        self.assertEqual(self.canvas.volume_event_point_limit(), 12000)
        self.assertEqual(self.publisher._target_point_count(), 12000)
        self.state.level_info = None
        published = []
        original_publish = self.publisher._publish

        def capture(topic, payload):
            published.append(int(np.asarray(payload["targets"]).shape[0]))
            return original_publish(topic, payload)

        with mock.patch.object(self.publisher, "_publish", side_effect=capture):
            self.assertTrue(self.publisher._emit_intro(SimpleNamespace(), self.state))
        self.assertEqual(len(published), 1)
        self.assertLessEqual(published[0], 12000)

        self.canvas.clear_volume_event_point_limit("voxel_swarm_intro")
        self.assertIsNone(self.canvas.volume_event_point_limit())
        self.assertEqual(self.publisher._target_point_count(), 60000)

    def test_limit_is_clamped_and_multiple_plugins_take_maximum(self):
        self.canvas.set_volume_event_point_limit("p1", 5000)
        self.canvas.set_volume_event_point_limit("p2", 9000)
        self.assertEqual(self.canvas.volume_event_point_limit(), 9000)
        self.canvas.clear_volume_event_point_limit("p2")
        self.assertEqual(self.canvas.volume_event_point_limit(), 5000)
        self.canvas.set_volume_event_point_limit("p1", 10)
        self.assertEqual(self.publisher._target_point_count(), 256)
        self.canvas.set_volume_event_point_limit("p1", 10 ** 7)
        self.assertEqual(self.publisher._target_point_count(), 200000)


if __name__ == "__main__":
    unittest.main()
