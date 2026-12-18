# -*- coding: utf-8 -*-
"""voxel_swarm_intro 向画布注册 / 更新 / 清除体事件抽样点数请求。"""
from __future__ import annotations

import unittest

from plugins.voxel_swarm_intro.swarm import MIN_POINTS
from tests.plugins.voxel_swarm_intro._voxel_test_support import FakeCanvas, make_runtime


class _LimitCanvas(FakeCanvas):
    def __init__(self):
        super().__init__()
        self.limit_calls = []
        self.clear_calls = []

    def set_volume_event_point_limit(self, plugin_id, count):
        self.limit_calls.append((plugin_id, int(count)))

    def clear_volume_event_point_limit(self, plugin_id):
        self.clear_calls.append(plugin_id)


class VoxelPointLimitRegistrationTests(unittest.TestCase):
    def test_runtime_syncs_points_and_clears_on_close(self):
        canvas = _LimitCanvas()
        runtime = make_runtime(canvas=canvas)
        self.addCleanup(runtime.close)
        self.assertEqual(canvas.limit_calls[-1], ("voxel_swarm_intro", 60000))

        runtime.update_params({"points": 12000})
        self.assertEqual(canvas.limit_calls[-1], ("voxel_swarm_intro", 12000))

        runtime.update_params({"points": 10})
        self.assertEqual(canvas.limit_calls[-1], ("voxel_swarm_intro", MIN_POINTS))

        runtime.update_params({"points": 150000})
        self.assertEqual(canvas.limit_calls[-1], ("voxel_swarm_intro", 150000))

        runtime.close()
        self.assertEqual(canvas.clear_calls, ["voxel_swarm_intro"])


if __name__ == "__main__":
    unittest.main()
