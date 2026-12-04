# -*- coding: utf-8 -*-
"""API 4 端到端：真实构建并安装「体素蜂群入场」插件 → 主窗口触发 → 面板重播。

插件走真实的构建与安装事务（`build_plugin.py` + `install_package`），宿主会话、
抽样、协议校验与主窗口的触发入口都走真实代码；只有体渲染会话、叠加层与时钟用
`tests.support.volume_intro` 里的替身，所以不需要 OpenGL。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from bandscope.app.refactored_app import My3DAnalyzer
from bandscope.app.source_workspace import SourceWorkspaceMixin
from bandscope.core.source_session import ENTRY_MAT, ENTRY_NPZ
from bandscope.extensions.plugin_host import INTRO_SAMPLE_SEED, PluginSession
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    intro_world_positions,
    sample_intro_targets,
)
from bandscope.rendering.volume_intro import intro_rgba
from plugins.voxel_swarm_intro.swarm import DEFAULT_DURATION, DEFAULT_POINTS
from scripts.release.build_plugin import build as build_package
from tests.support.plugins import INTRO_HOST_VERSION, install_synthetic
from tests.support.volume_intro import (
    LEVEL_INFO,
    FakeClock,
    FakeOverlay,
    FakeVolumeSession,
    make_window,
    synthetic_volume,
)

PLUGIN_ID = "voxel_swarm_intro"


class _RecordingOverlay(FakeOverlay):
    """除了记录帧数，还留下最后一帧的位置与颜色，供契约核对。"""

    def __init__(self):
        super().__init__()
        self.last_positions = None
        self.last_rgba = None

    def show(self, positions, rgba, *, opacity=1.0, size=1.0, shape="cube", render=True):
        super().show(positions, rgba, opacity=opacity, size=size, shape=shape, render=render)
        self.last_positions = np.array(positions, dtype=np.float32, copy=True)
        self.last_rgba = np.array(rgba, dtype=np.float32, copy=True)


class SwarmIntroFlowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication

        from bandscope.app.qt_bootstrap import configure_qt_plugin_path

        configure_qt_plugin_path()
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.sandbox = Path(self._root.name)
        self.root = self.sandbox / "extensions"

        archive = build_package(PLUGIN_ID, self.sandbox / "release", INTRO_HOST_VERSION)
        install_synthetic(archive, root=self.root, app_version=INTRO_HOST_VERSION)
        self.manager = PluginManager(app_version=INTRO_HOST_VERSION, root=self.root)
        self.manager.startup()
        self.addCleanup(self.manager.shutdown)
        record = self.manager.record(PLUGIN_ID)
        self.assertTrue(record.ready, record.load_error)
        self.plugin = record.instance

        self.volume_session = FakeVolumeSession(synthetic_volume())
        self.window = make_window(self.volume_session)
        self.clock = FakeClock()
        self.overlay = _RecordingOverlay()
        self.session = PluginSession(
            self.window, manager=self.manager, intro_overlay=self.overlay
        )
        self.addCleanup(self.session.shutdown)
        patcher = mock.patch(
            "bandscope.extensions.plugin_host.time.perf_counter", self.clock
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        # 主窗口桩：入场触发入口只读这两样东西。
        self.analyzer = My3DAnalyzer.__new__(My3DAnalyzer)
        self.analyzer.plugin_session = self.session

    # -- 驱动 -----------------------------------------------------------
    def load_new_data(self):
        """模拟「刚加载完一份文件」：数据源层置位，主窗口在三维渲染后取走。"""
        self.analyzer.__dict__["_pending_volume_intro"] = True
        self.analyzer._maybe_start_volume_intro()
        timer = self.session._intro_timer
        if timer is not None:
            timer.stop()

    def make_panel(self):
        panel = self.plugin.create_panel(self.session.host_for(PLUGIN_ID))
        self.addCleanup(panel.deleteLater)
        return panel

    def expected_targets(self, count):
        flat, weights = sample_intro_targets(
            self.volume_session.level_data,
            self.volume_session.level_info,
            count=count,
            seed=INTRO_SAMPLE_SEED,
        )
        positions = intro_world_positions(
            flat,
            self.volume_session.shape,
            origin=self.volume_session.world_frame()[0],
            spacing=self.volume_session.world_frame()[1],
        )
        return positions, weights

    # -- 主窗口触发 -----------------------------------------------------
    def test_loading_new_data_plays_the_swarm_exactly_once(self):
        self.load_new_data()
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.overlay.frames), 1)
        self.assertFalse(self.volume_session.volume.visible)
        # 标志已被取走：同一次加载之后的普通刷新不会重播。
        self.analyzer._maybe_start_volume_intro()
        self.assertEqual(len(self.overlay.frames), 1)

    def test_ordinary_refresh_never_plays_the_swarm(self):
        self.analyzer._maybe_start_volume_intro()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertTrue(self.volume_session.volume.visible)

    def test_missing_session_or_failing_begin_never_breaks_rendering(self):
        self.analyzer.plugin_session = None
        self.analyzer.__dict__["_pending_volume_intro"] = True
        self.analyzer._maybe_start_volume_intro()

        class _Boom:
            def begin_volume_intro(self):
                raise RuntimeError("boom")

        self.analyzer.plugin_session = _Boom()
        self.analyzer.__dict__["_pending_volume_intro"] = True
        self.analyzer._maybe_start_volume_intro()
        self.assertEqual(self.overlay.frames, [])

    # -- 契约 -----------------------------------------------------------
    def test_particles_land_exactly_on_the_sampled_voxels(self):
        self.load_new_data()
        expected, weights = self.expected_targets(DEFAULT_POINTS)
        # 进度 1 的那一帧叠加层已经淡到看不见，宿主不再画它；落位契约直接向插件要。
        frame = self.plugin.volume_intro_frame(self.session._intro.source, 1.0)
        np.testing.assert_allclose(frame.positions, expected, atol=1e-4)
        np.testing.assert_allclose(frame.scalars, weights, atol=1e-6)
        np.testing.assert_allclose(
            intro_rgba(frame.scalars, "magma", LEVEL_INFO),
            intro_rgba(weights, "magma", LEVEL_INFO),
            atol=1e-5,
        )
        self.assertAlmostEqual(frame.opacity, 1.0)
        self.assertAlmostEqual(frame.size, 1.0)
        self.assertEqual(frame.shape, "cube")

    def test_handoff_cross_fades_into_the_real_volume(self):
        self.load_new_data()
        expected, _weights = self.expected_targets(DEFAULT_POINTS)
        volume = self.volume_session.volume
        base = volume.GetProperty().GetScalarOpacityUnitDistance()
        half_diagonal = 0.5 * float(
            np.linalg.norm(np.asarray(self.volume_session.shape) - 1)
        )

        self.clock.advance(DEFAULT_DURATION * 0.8)
        self.session._tick_volume_intro()
        frame = self.overlay.frames[-1]
        self.assertEqual(frame["count"], expected.shape[0])
        # 交接中段：叠加层半淡、真实体素半显，粒子已经基本落位。
        self.assertGreater(frame["opacity"], 0.0)
        self.assertLess(frame["opacity"], 1.0)
        self.assertTrue(volume.visible)
        self.assertGreater(volume.GetProperty().GetScalarOpacityUnitDistance(), base)
        self.assertTrue(self.session.intro_active)
        drift = float(
            np.mean(np.linalg.norm(self.overlay.last_positions - expected, axis=1))
        )
        self.assertLess(drift, 0.25 * half_diagonal)

        # 进度 1：入场结束，叠加层清理，真实体素的不透明度回到基准。
        self.clock.advance(DEFAULT_DURATION * 0.2)
        self.session._tick_volume_intro()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.cleared, 1)
        self.assertTrue(volume.visible)
        self.assertEqual(volume.GetProperty().GetScalarOpacityUnitDistance(), base)

    def test_swarm_starts_outside_the_volume_and_converges(self):
        self.load_new_data()
        expected, _weights = self.expected_targets(DEFAULT_POINTS)

        def drift():
            """每个粒子离自己目标体素的平均距离。"""
            return float(
                np.mean(np.linalg.norm(self.overlay.last_positions - expected, axis=1))
            )

        start = drift()
        self.clock.advance(DEFAULT_DURATION * 0.5)
        self.session._tick_volume_intro()
        middle = drift()
        self.clock.advance(DEFAULT_DURATION * 0.47)
        self.session._tick_volume_intro()
        late = drift()
        # 粒子从数据体外出发：开场离目标的距离超过数据体的半对角线。
        half_diagonal = 0.5 * float(
            np.linalg.norm((np.asarray(self.volume_session.shape) - 1) * np.asarray([1.0, 1.0, 1.0]))
        )
        self.assertGreater(start, half_diagonal)
        # 中段收拢、末段基本落位：离目标的距离单调下降。
        self.assertGreater(start, middle)
        self.assertGreater(middle, late)
        self.assertLess(late, 0.05 * half_diagonal)
        self.assertTrue(self.session.intro_active)
        # 进度 1：入场结束，宿主清掉叠加层。
        self.clock.advance(DEFAULT_DURATION * 0.03)
        self.session._tick_volume_intro()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.cleared, 1)

    # -- 面板 -----------------------------------------------------------
    def test_replay_button_plays_the_swarm_again(self):
        panel = self.make_panel()
        self.load_new_data()
        self.assertEqual(len(self.overlay.frames), 1)
        panel.btn_replay.click()
        self.session._intro_timer.stop()
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.overlay.frames), 2)
        self.assertFalse(self.volume_session.volume.visible)

    def test_switch_off_stops_automatic_playback(self):
        panel = self.make_panel()
        panel.switch_enabled.setChecked(False)
        self.assertEqual(self.plugin.volume_intro_point_count(), 0)
        self.load_new_data()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertTrue(self.volume_session.volume.visible)
        # 关掉之后仍然可以手动重播。
        panel.switch_enabled.setChecked(True)
        panel.btn_replay.click()
        self.session._intro_timer.stop()
        self.assertTrue(self.session.intro_active)

    def test_slider_point_count_reaches_the_host_sampler(self):
        panel = self.make_panel()
        panel._sliders["points"][0].setValue(5)  # 刻度 0.001 → 5000 个粒子
        self.assertEqual(self.plugin.volume_intro_point_count(), 5000)
        self.load_new_data()
        expected, _weights = self.expected_targets(5000)
        self.assertEqual(self.overlay.frames[0]["count"], expected.shape[0])
        self.assertEqual(expected.shape[0], 5000)

    def test_replay_button_reports_when_there_is_no_3d_view(self):
        panel = self.make_panel()
        window = make_window(self.volume_session, view_3d=False)
        session = PluginSession(window, manager=self.manager, intro_overlay=self.overlay)
        self.addCleanup(session.shutdown)
        panel.deleteLater()
        self.plugin._host = session.host_for(PLUGIN_ID)
        notes = []
        session.notify = lambda message, *, level="info": notes.append(message)
        panel.btn_replay.click()
        self.assertFalse(session.intro_active)
        self.assertEqual(len(notes), 1)
        self.assertIn("入场效果没有启动", notes[0])


class SourceTriggerTests(unittest.TestCase):
    """数据源层：只有真正加载成功才置入场标志；失败或中止都不留标志。"""

    def _workspace(self, *, load_ok=True, commit_error=None):
        workspace = SourceWorkspaceMixin.__new__(SourceWorkspaceMixin)
        workspace._pending_volume_intro = False
        workspace.calls = []

        def _begin():
            workspace.calls.append("begin")
            return "previous"

        def _prepare(core, info, target_path):
            workspace.calls.append("prepare")

        def _commit(previous_id, **kwargs):
            workspace.calls.append(("commit", kwargs))
            if commit_error is not None:
                raise commit_error

        def _abort(previous_id):
            workspace.calls.append("abort")

        def _message(*args, **kwargs):
            workspace.calls.append("message")

        workspace._begin_source_transaction = _begin
        workspace._prepare_new_source_state = _prepare
        workspace._commit_source_transaction = _commit
        workspace._abort_source_transaction = _abort
        workspace._show_message = _message

        class _Core:
            def load_npz(self, path, **kwargs):
                return (bool(load_ok), {"path": path})

        return workspace, _Core

    def test_successful_load_arms_the_intro(self):
        workspace, core = self._workspace()
        with mock.patch("bandscope.app.source_workspace.AnalyzerCore", core):
            self.assertTrue(workspace.open_npz_source("a.npz", "b.npz"))
        self.assertTrue(workspace._pending_volume_intro)
        commit = [call for call in workspace.calls if isinstance(call, tuple)]
        self.assertEqual(len(commit), 1)
        self.assertEqual(commit[0][1]["entry_kind"], ENTRY_NPZ)
        self.assertTrue(commit[0][1]["reset_camera"])

    def test_mat_sources_are_armed_too(self):
        workspace, core = self._workspace()
        with mock.patch("bandscope.app.source_workspace.AnalyzerCore", core):
            self.assertTrue(workspace.open_npz_source("a.mat", "b.mat"))
        self.assertTrue(workspace._pending_volume_intro)
        commit = [call for call in workspace.calls if isinstance(call, tuple)]
        self.assertEqual(commit[0][1]["entry_kind"], ENTRY_MAT)

    def test_failed_load_does_not_arm_the_intro(self):
        workspace, core = self._workspace(load_ok=False)
        with mock.patch("bandscope.app.source_workspace.AnalyzerCore", core):
            self.assertFalse(workspace.open_npz_source("a.npz", "b.npz"))
        self.assertFalse(workspace._pending_volume_intro)
        self.assertIn("message", workspace.calls)

    def test_aborted_transaction_leaves_no_flag_behind(self):
        workspace, core = self._workspace(commit_error=RuntimeError("commit failed"))
        with mock.patch("bandscope.app.source_workspace.AnalyzerCore", core):
            with self.assertRaises(RuntimeError):
                workspace.open_npz_source("a.npz", "b.npz")
        # 事务已回滚：旧数据还在，入场标志不能留给它。
        self.assertFalse(workspace._pending_volume_intro)
        self.assertIn("abort", workspace.calls)


if __name__ == "__main__":
    unittest.main()
