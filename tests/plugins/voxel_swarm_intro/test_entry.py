# -*- coding: utf-8 -*-
"""插件入口：声明、粒子状态生命周期、参数恢复与重播。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.extensions.api import (
    Plugin,
    VolumeIntroSource,
    validate_volume_intro_points,
)
from plugins.voxel_swarm_intro.entry import VoxelSwarmIntroPlugin
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_DURATION,
    DEFAULT_POINTS,
    MAX_POINTS,
    SwarmParams,
)


class FakeHost:
    """只实现插件面板用到的宿主接口。"""

    def __init__(self, replay=True):
        self.replay = replay
        self.replay_calls = 0
        self.notes = []

    def replay_volume_intro(self):
        self.replay_calls += 1
        return self.replay

    def notify(self, message, *, level="info"):
        self.notes.append((str(message), str(level)))


def make_source(count=256, token="token-a"):
    rng = np.random.default_rng(3)
    return VolumeIntroSource(
        plugin_id="voxel_swarm_intro",
        source_token=token,
        shape=(30, 30, 40),
        spacing=(4.0, 4.0, 3.0),
        origin=(0.0, 0.0, 0.0),
        targets=rng.random((count, 3)).astype(np.float32) * 120.0,
        weights=rng.random(count).astype(np.float32),
    )


class EntryTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bandscope.app.qt_bootstrap import configure_qt_plugin_path

        configure_qt_plugin_path()
        cls.app = QApplication.instance() or QApplication([])


class DeclarationTests(EntryTestCase):
    def test_is_a_plugin_and_declares_defaults(self):
        plugin = VoxelSwarmIntroPlugin()
        self.assertIsInstance(plugin, Plugin)
        self.assertEqual(plugin.volume_intro_point_count(), DEFAULT_POINTS)
        self.assertAlmostEqual(plugin.volume_intro_duration(), DEFAULT_DURATION)

    def test_disabled_plugin_asks_for_no_points(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_state({"enabled": False})
        self.assertEqual(plugin.volume_intro_point_count(), 0)

    def test_declared_values_follow_the_saved_state(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_state({"points": 30000, "duration": 3.5})
        self.assertEqual(plugin.volume_intro_point_count(), 30000)
        self.assertAlmostEqual(plugin.volume_intro_duration(), 3.5)

    def test_declared_point_count_is_capped_by_the_plugin_limit(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_state({"points": 10 ** 7})
        self.assertEqual(plugin.volume_intro_point_count(), MAX_POINTS)


class FrameTests(EntryTestCase):
    def test_frames_need_a_prepared_swarm(self):
        plugin = VoxelSwarmIntroPlugin()
        source = make_source()
        # 没准备过：按协议返回 None，宿主据此结束。
        self.assertIsNone(plugin.volume_intro_frame(source, 0.5))
        plugin.on_volume_intro_started(source)
        frame = plugin.volume_intro_frame(source, 0.5)
        self.assertIsNotNone(frame)
        self.assertEqual(frame.positions.shape, source.targets.shape)

    def test_frames_carry_a_stable_landing_schedule(self):
        plugin = VoxelSwarmIntroPlugin()
        source = make_source()
        plugin.on_volume_intro_started(source)
        first = plugin.volume_intro_frame(source, 0.0)
        self.assertEqual(first.landing.shape, (source.point_count,))
        for progress in (0.3, 0.7, 1.0):
            frame = plugin.volume_intro_frame(source, progress)
            np.testing.assert_array_equal(frame.landing, first.landing)
            validated = validate_volume_intro_points(frame)
            self.assertEqual(validated.landing.shape, (source.point_count,))

    def test_frame_for_another_source_is_refused(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.on_volume_intro_started(make_source(token="token-a"))
        self.assertIsNone(plugin.volume_intro_frame(make_source(token="token-b"), 0.3))

    def test_finish_releases_the_swarm(self):
        plugin = VoxelSwarmIntroPlugin()
        source = make_source()
        plugin.on_volume_intro_started(source)
        plugin.on_volume_intro_finished(source, completed=True)
        self.assertIsNone(plugin.volume_intro_frame(source, 0.5))

    def test_finish_for_another_source_keeps_the_current_swarm(self):
        plugin = VoxelSwarmIntroPlugin()
        source = make_source(token="token-a")
        plugin.on_volume_intro_started(source)
        plugin.on_volume_intro_finished(make_source(token="token-b"), completed=False)
        self.assertIsNotNone(plugin.volume_intro_frame(source, 0.5))

    def test_new_data_clears_the_swarm_but_keeps_parameters(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_state({"points": 12000})
        plugin.on_volume_intro_started(make_source())
        plugin.reset_for_new_data()
        self.assertIsNone(plugin.volume_intro_frame(make_source(), 0.5))
        self.assertEqual(plugin.volume_intro_point_count(), 12000)

    def test_failed_preparation_ends_the_intro_with_a_note(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        plugin.create_panel(host)
        plugin.on_volume_intro_started(make_source(count=0))
        self.assertIsNone(plugin.volume_intro_frame(make_source(count=0), 0.5))
        self.assertTrue(any(level == "warning" for _text, level in host.notes))


class StateTests(EntryTestCase):
    def test_state_round_trips(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_state({"enabled": False, "points": 8000, "magnet": 3.0})
        state = plugin.export_state()
        self.assertFalse(state["enabled"])
        self.assertEqual(state["points"], 8000)
        self.assertEqual(state["magnet"], 3.0)

    def test_garbage_state_falls_back_to_defaults(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_state({"points": None, "duration": "x", "schema": "y", "size": float("inf")})
        state = plugin.export_state()
        self.assertEqual(state["points"], DEFAULT_POINTS)
        self.assertEqual(state["duration"], DEFAULT_DURATION)
        self.assertEqual(state["size"], 1.0)

    def test_empty_state_is_ignored(self):
        plugin = VoxelSwarmIntroPlugin()
        before = plugin.export_state()
        plugin.restore_state({})
        self.assertEqual(plugin.export_state(), before)

    def test_newer_schema_warns_but_restores(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        plugin.create_panel(host)
        plugin.restore_state({"schema": 99, "points": 9000})
        self.assertEqual(plugin.volume_intro_point_count(), 9000)
        self.assertTrue(any(level == "warning" for _text, level in host.notes))


class PanelTests(EntryTestCase):
    def test_panel_is_created_and_bound_to_the_host(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        panel = plugin.create_panel(host)
        self.addCleanup(panel.deleteLater)
        self.assertIsInstance(panel, QWidget)

    def test_replay_button_calls_the_host(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        panel = plugin.create_panel(host)
        self.addCleanup(panel.deleteLater)
        panel.btn_replay.click()
        self.assertEqual(host.replay_calls, 1)

    def test_refused_replay_explains_why(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost(replay=False)
        panel = plugin.create_panel(host)
        self.addCleanup(panel.deleteLater)
        panel.btn_replay.click()
        self.assertEqual(host.replay_calls, 1)
        self.assertTrue(any("三维" in text for text, _level in host.notes))

    def test_parameter_change_drops_the_prepared_swarm(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        panel = plugin.create_panel(host)
        self.addCleanup(panel.deleteLater)
        source = make_source()
        plugin.on_volume_intro_started(source)
        panel._sliders["points"][0].setValue(30)
        self.assertEqual(plugin.volume_intro_point_count(), 30000)
        self.assertIsNone(plugin.volume_intro_frame(source, 0.5))

    def test_release_drops_references(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.create_panel(FakeHost())
        plugin.release()
        self.assertIsNone(plugin._panel)
        self.assertIsNone(plugin._host)


if __name__ == "__main__":
    unittest.main()
