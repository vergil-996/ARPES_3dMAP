# -*- coding: utf-8 -*-
"""插件入口：声明、粒子状态生命周期、设置入口与重播。"""
import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtCore import QEvent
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
)


class FakeHost:
    """只实现插件用到的宿主接口：重播、提示与按插件 ID 保存的默认值。"""

    def __init__(self, replay=True, defaults=None):
        self.replay = replay
        self.replay_calls = 0
        self.notes = []
        self._defaults = dict(defaults or {})

    def replay_volume_intro(self):
        self.replay_calls += 1
        return self.replay

    def notify(self, message, *, level="info"):
        self.notes.append((str(message), str(level)))

    def defaults(self):
        return dict(self._defaults)

    def set_defaults(self, values):
        self._defaults = dict(values or {})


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


class ManifestTests(unittest.TestCase):
    """清单与当前宿主对得上：入场与过渡两项能力都在，版本声明可被宿主接受。"""

    def test_manifest_declares_both_overlays_and_matches_the_host(self):
        import json
        from pathlib import Path

        from bandscope.app_metadata import APP_VERSION
        from bandscope.extensions import compat

        manifest = Path(__file__).resolve().parents[3] / "plugins" / "voxel_swarm_intro" / "plugin.json"
        payload = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertIn("volume_intro_overlay", payload["capabilities"])
        self.assertIn("volume_transition_overlay", payload["capabilities"])
        self.assertIn("plugin_settings", payload["capabilities"])
        verdict = compat.evaluate_compatibility(
            name=payload["name"],
            requires_app=payload["requires_app"],
            api_version=payload["api_version"],
            capabilities=tuple(payload["capabilities"]),
            app_version=APP_VERSION,
        )
        self.assertTrue(verdict.ok, verdict.reason)


class EntryTestCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from bandscope.app.qt_bootstrap import configure_qt_plugin_path

        configure_qt_plugin_path()
        cls.app = QApplication.instance() or QApplication([])

    def close_panel(self, panel):
        """宿主关闭设置对话框的方式：摘掉父控件并交给事件循环销毁。

        ``processEvents()`` 不处理延迟删除事件，这里显式送一次，等价于真实事件循环
        在下一轮把面板删掉。
        """
        panel.setParent(None)
        panel.deleteLater()
        self.app.processEvents()
        QApplication.sendPostedEvents(None, QEvent.DeferredDelete)


class DeclarationTests(EntryTestCase):
    def test_is_a_plugin_and_declares_defaults(self):
        plugin = VoxelSwarmIntroPlugin()
        self.assertIsInstance(plugin, Plugin)
        self.assertEqual(plugin.volume_intro_point_count(), DEFAULT_POINTS)
        self.assertAlmostEqual(plugin.volume_intro_duration(), DEFAULT_DURATION)

    def test_disabled_plugin_asks_for_no_points(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_settings({"enabled": False})
        self.assertEqual(plugin.volume_intro_point_count(), 0)

    def test_declared_values_follow_the_saved_settings(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_settings({"points": 30000, "duration": 3.5})
        self.assertEqual(plugin.volume_intro_point_count(), 30000)
        self.assertAlmostEqual(plugin.volume_intro_duration(), 3.5)

    def test_declared_point_count_is_capped_by_the_plugin_limit(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_settings({"points": 10 ** 7})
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
        plugin.restore_settings({"points": 12000})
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


class SettingsTests(EntryTestCase):
    def test_settings_round_trip(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_settings({"enabled": False, "points": 8000, "magnet": 3.0})
        state = plugin.export_settings()
        self.assertFalse(state["enabled"])
        self.assertEqual(state["points"], 8000)
        self.assertEqual(state["magnet"], 3.0)

    def test_garbage_settings_fall_back_to_defaults(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_settings({"points": None, "duration": "x", "schema": "y", "size": float("inf")})
        state = plugin.export_settings()
        self.assertEqual(state["points"], DEFAULT_POINTS)
        self.assertEqual(state["duration"], DEFAULT_DURATION)
        self.assertEqual(state["size"], 1.0)

    def test_empty_settings_reset_to_factory_defaults(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_settings({"enabled": False, "points": 8000})
        plugin.restore_settings({})
        state = plugin.export_settings()
        self.assertTrue(state["enabled"])
        self.assertEqual(state["points"], DEFAULT_POINTS)

    def test_newer_schema_warns_but_restores(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        plugin.create_panel(host)
        plugin.restore_settings({"schema": 99, "points": 9000})
        self.assertEqual(plugin.volume_intro_point_count(), 9000)
        self.assertTrue(any(level == "warning" for _text, level in host.notes))


class PageStateTests(EntryTestCase):
    def test_page_state_no_longer_carries_parameters(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_state({"enabled": False, "points": 8000})
        self.assertEqual(plugin.export_state(), {})
        self.assertEqual(plugin.volume_intro_point_count(), DEFAULT_POINTS)
        self.assertTrue(plugin.export_settings()["enabled"])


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

    def test_replay_while_disabled_points_at_the_settings_entry(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        panel = plugin.create_panel(host)
        self.addCleanup(panel.deleteLater)
        plugin.restore_settings({"enabled": False})
        panel.btn_replay.click()
        self.assertEqual(host.replay_calls, 0)
        self.assertTrue(any("设置" in text for text, _level in host.notes))

    def test_release_drops_references(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.create_panel(FakeHost())
        plugin.release()
        self.assertIsNone(plugin._panel)
        self.assertIsNone(plugin._settings_panel)
        self.assertIsNone(plugin._host)


class SettingsPanelTests(EntryTestCase):
    def test_settings_panel_reflects_the_current_parameters(self):
        plugin = VoxelSwarmIntroPlugin()
        plugin.restore_settings({"points": 30000, "duration": 3.0})
        panel = plugin.create_settings_panel(FakeHost())
        self.addCleanup(panel.deleteLater)
        self.assertIsInstance(panel, QWidget)
        self.assertEqual(panel._sliders["points"][0].value(), 30)
        self.assertEqual(panel._sliders["duration"][1].text(), "3.0")

    def test_parameter_change_drops_the_prepared_swarm(self):
        plugin = VoxelSwarmIntroPlugin()
        panel = plugin.create_settings_panel(FakeHost())
        self.addCleanup(panel.deleteLater)
        source = make_source()
        plugin.on_volume_intro_started(source)
        panel._sliders["points"][0].setValue(30)
        self.assertEqual(plugin.volume_intro_point_count(), 30000)
        self.assertIsNone(plugin.volume_intro_frame(source, 0.5))

    def test_export_settings_reflects_panel_edits(self):
        plugin = VoxelSwarmIntroPlugin()
        panel = plugin.create_settings_panel(FakeHost())
        self.addCleanup(panel.deleteLater)
        panel.switch_enabled.setChecked(False)
        panel._sliders["size"][0].setValue(18)
        state = plugin.export_settings()
        self.assertFalse(state["enabled"])
        self.assertAlmostEqual(state["size"], 1.8)

    def test_restore_settings_resets_a_live_panel(self):
        plugin = VoxelSwarmIntroPlugin()
        panel = plugin.create_settings_panel(FakeHost())
        self.addCleanup(panel.deleteLater)
        panel._sliders["points"][0].setValue(30)
        plugin.restore_settings({"points": 5000})
        self.assertEqual(panel._sliders["points"][0].value(), 5)
        self.assertEqual(plugin.volume_intro_point_count(), 5000)
        self.assertIs(panel.params, plugin._params)

    def test_saved_defaults_are_loaded_when_the_card_is_created(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost(defaults={"points": 30000, "enabled": False})
        plugin.create_panel(host)
        state = plugin.export_settings()
        self.assertEqual(state["points"], 30000)
        self.assertFalse(state["enabled"])
        self.assertEqual(plugin.volume_intro_point_count(), 0)

    def test_saved_defaults_are_not_reloaded_behind_the_hosts_back(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost(defaults={"points": 30000})
        plugin.create_panel(host)
        host.set_defaults({"points": 9000})
        plugin.create_settings_panel(host)
        self.assertEqual(plugin.export_settings()["points"], 30000)

    def test_closing_without_saving_reverts_to_saved_defaults(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost(defaults={"points": 5000})
        plugin.create_panel(host)
        panel = plugin.create_settings_panel(host)
        panel._sliders["points"][0].setValue(30)
        self.assertEqual(plugin.volume_intro_point_count(), 30000)
        self.close_panel(panel)
        self.assertEqual(plugin.volume_intro_point_count(), 5000)

    def test_closing_after_saving_keeps_the_saved_values(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        panel = plugin.create_settings_panel(host)
        panel._sliders["points"][0].setValue(30)
        host.set_defaults(plugin.export_settings())
        self.close_panel(panel)
        self.assertEqual(plugin.volume_intro_point_count(), 30000)

    def test_closing_without_any_saved_defaults_returns_to_factory_defaults(self):
        plugin = VoxelSwarmIntroPlugin()
        panel = plugin.create_settings_panel(FakeHost())
        panel._sliders["points"][0].setValue(30)
        self.close_panel(panel)
        self.assertEqual(plugin.volume_intro_point_count(), DEFAULT_POINTS)

    def test_a_destroyed_old_panel_does_not_clobber_the_current_one(self):
        plugin = VoxelSwarmIntroPlugin()
        host = FakeHost()
        first = plugin.create_settings_panel(host)
        second = plugin.create_settings_panel(host)
        second._sliders["points"][0].setValue(30)
        self.close_panel(first)
        self.assertEqual(plugin.volume_intro_point_count(), 30000)
        self.close_panel(second)
        self.assertEqual(plugin.volume_intro_point_count(), DEFAULT_POINTS)


if __name__ == "__main__":
    unittest.main()
