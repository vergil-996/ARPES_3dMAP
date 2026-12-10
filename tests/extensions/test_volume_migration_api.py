# -*- coding: utf-8 -*-
"""双视图迁移协议：VolumeIntroSource 的流向字段、Plugin 默认钩子与新能力导出。"""
import unittest

import numpy as np

from bandscope.extensions import api
from bandscope.extensions.api import (
    CAPABILITY_VOLUME_MIGRATION_OVERLAY,
    MIGRATION_CAPABILITIES,
    MIGRATION_KINDS,
    TRANSITION_KIND_MIGRATE_IN,
    TRANSITION_KIND_MIGRATE_OUT,
    Plugin,
    VolumeIntroSource,
)


def make_source(**overrides):
    payload = dict(plugin_id="sample", source_token="token", shape=(4, 5, 6))
    payload.update(overrides)
    return VolumeIntroSource(**payload)


class SourceBackwardCompatibilityTests(unittest.TestCase):
    """新增流向字段全部带默认值：旧构造调用与位置参数都不受影响。"""

    def test_old_construction_keeps_the_documented_defaults(self):
        source = make_source()
        self.assertIsNone(source.flow_direction)
        self.assertEqual(source.flow_distance, 0.0)
        self.assertEqual(source.flow_phase, (0.0, 1.0))
        self.assertEqual(source.kind, "intro")
        self.assertEqual(source.max_points, api.MAX_INTRO_POINTS)

    def test_old_positional_arguments_are_not_shifted(self):
        targets = np.zeros((2, 3), dtype=np.float32)
        weights = np.zeros(2, dtype=np.float32)
        source = VolumeIntroSource(
            "sample",
            "token",
            "page",
            "标题",
            (2, 3, 4),
            (0, 1, 0, 2, 0, 3),
            (2, 3, 4),
            (1.0, 2.0, 3.0),
            (10.0, 20.0, 30.0),
            targets,
            weights,
            1234,
            "exit",
        )
        self.assertEqual(source.page_id, "page")
        self.assertEqual(source.max_points, 1234)
        self.assertEqual(source.kind, "exit")
        self.assertEqual(source.point_count, 2)
        self.assertIsNone(source.flow_direction)
        self.assertEqual(source.flow_distance, 0.0)
        self.assertEqual(source.flow_phase, (0.0, 1.0))

    def test_migration_fields_are_carried_verbatim(self):
        source = make_source(
            kind=TRANSITION_KIND_MIGRATE_OUT,
            flow_direction=(0.0, 1.0, 0.0),
            flow_distance=12.5,
            flow_phase=(0.0, 0.55),
        )
        self.assertEqual(source.kind, TRANSITION_KIND_MIGRATE_OUT)
        self.assertEqual(source.flow_direction, (0.0, 1.0, 0.0))
        self.assertEqual(source.flow_distance, 12.5)
        self.assertEqual(source.flow_phase, (0.0, 0.55))


class MigrationHookTests(unittest.TestCase):
    """Plugin 基类的五个迁移钩子默认不参与，旧插件不会被迫实现新方法。"""

    class Minimal(Plugin):
        def create_panel(self, host):
            return None

    def test_default_plugin_does_not_take_part(self):
        plugin = self.Minimal()
        self.assertEqual(plugin.volume_migration_point_count(), 0)
        self.assertEqual(plugin.volume_migration_duration(), 0.0)
        self.assertIsNone(plugin.on_volume_migration_started(None))
        self.assertIsNone(plugin.volume_migration_frame(None, 0.5))
        self.assertIsNone(plugin.on_volume_migration_finished(None, completed=True))


class ExportTests(unittest.TestCase):
    """插件从 bandscope.extensions.api 导入这些常量，api 必须再导出。"""

    def test_api_reexports_the_migration_symbols(self):
        self.assertEqual(api.CAPABILITY_VOLUME_MIGRATION_OVERLAY, "volume_migration_overlay")
        self.assertEqual(
            api.MIGRATION_CAPABILITIES, (CAPABILITY_VOLUME_MIGRATION_OVERLAY,)
        )
        self.assertEqual(api.MIGRATION_KINDS, MIGRATION_KINDS)
        self.assertEqual(api.TRANSITION_KIND_MIGRATE_OUT, "migrate_out")
        self.assertEqual(api.TRANSITION_KIND_MIGRATE_IN, "migrate_in")


if __name__ == "__main__":
    unittest.main()
