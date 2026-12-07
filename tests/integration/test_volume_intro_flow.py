# -*- coding: utf-8 -*-
"""API 5 端到端：真实构建并安装「体素蜂群入场」插件 → 主窗口触发 → 粒子落位即点亮。

插件走真实的构建与安装事务（build_plugin.py + install_package），宿主会话、抽样、
协议校验、到达场、逐体素揭示与主窗口的触发入口都走真实代码；体渲染会话是真实的
VolumeRenderSession（离屏，不绘制像素），叠加层与时钟用 tests.support.volume_intro
里的替身，所以不需要 OpenGL。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
import pyvista as pv
from PyQt5.QtCore import QEvent

from bandscope.app.refactored_app import My3DAnalyzer, _hold_plotter_render
from bandscope.app.source_workspace import SourceWorkspaceMixin
from bandscope.core.source_session import ENTRY_MAT, ENTRY_NPZ
from bandscope.extensions.plugin_host import (
    INTRO_REVEAL_WIDTH,
    INTRO_SAMPLE_SEED,
    PluginSession,
)
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    intro_world_positions,
    reveal_factor,
    sample_intro_targets,
    vtk_flat_indices,
)
from bandscope.rendering.render_core import VolumeRenderSession
from bandscope.rendering.volume_intro import intro_rgba
from plugins.voxel_swarm_intro.swarm import (
    DEFAULT_DURATION,
    DEFAULT_POINTS,
    LANDING_SPAN,
    REVEAL_START,
)
from scripts.release.build_plugin import build as build_package
from tests.support.plugins import INTRO_HOST_VERSION, install_synthetic
from tests.support.volume_intro import (
    LEVELS,
    FakeClock,
    FakeOverlay,
    RecordingReveal,
    make_volume_session,
    make_window,
    synthetic_volume,
)

PLUGIN_ID = "voxel_swarm_intro"


class _MemorySettings:
    """替身窗口用的内存设置：默认值读写不落到用户注册表。"""

    def __init__(self):
        self._values = {}

    def value(self, key, default="", type=None):  # noqa: A002 - 与 QSettings.value 同名
        return self._values.get(key, default)

    def setValue(self, key, value):
        self._values[key] = value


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

        self.volume_session, self.plotter = make_volume_session()
        self.addCleanup(self.plotter.close)
        self.window = make_window(self.volume_session)
        self.window.settings = _MemorySettings()
        self.clock = FakeClock()
        self.overlay = FakeOverlay()
        self.session = PluginSession(
            self.window, manager=self.manager, intro_overlay=self.overlay
        )
        self.addCleanup(self.session.shutdown)

        RecordingReveal.log = []
        RecordingReveal.created = []
        self.addCleanup(setattr, RecordingReveal, "log", None)
        self.addCleanup(setattr, RecordingReveal, "created", None)
        reveal_patcher = mock.patch(
            "bandscope.rendering.render_core.VolumeReveal", RecordingReveal
        )
        reveal_patcher.start()
        self.addCleanup(reveal_patcher.stop)
        self.reveal_log = RecordingReveal.log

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

    def tick(self, seconds=0.0):
        if seconds:
            self.clock.advance(seconds)
        self.session._tick_volume_intro()

    def advance_to(self, progress):
        """把时钟拨到指定进度并跑一帧；进度 1 多给一点余量，保证这一帧收尾。"""
        run = self.session._intro
        self.assertIsNotNone(run, "入场没有在播放")
        elapsed = self.clock.now - run.started_at
        target = run.duration * float(progress)
        self.tick(max(0.0, target - elapsed) + (1e-6 if progress >= 1.0 else 0.0))

    def make_panel(self):
        """三维视图「外观」页的卡片：只有重播入口。"""
        panel = self.plugin.create_panel(self.session.host_for(PLUGIN_ID))
        self.addCleanup(panel.deleteLater)
        return panel

    def make_settings_panel(self):
        """插件管理「设置」入口里的参数面板。"""
        panel = self.plugin.create_settings_panel(self.session.host_for(PLUGIN_ID))
        self.addCleanup(panel.deleteLater)
        return panel

    def close_settings_panel(self, panel):
        """宿主关闭设置对话框：释放面板并交给事件循环销毁。

        ``processEvents()`` 不处理延迟删除事件，这里显式送一次，等价于真实事件循环
        在下一轮把面板删掉。
        """
        self.session.release_settings_panel(PLUGIN_ID)
        panel.setParent(None)
        panel.deleteLater()
        self.app.processEvents()
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)

    def expected_targets(self, count):
        """宿主会抽出的目标体素：场景坐标、显示位置与 C 序平铺下标。"""
        flat, weights = sample_intro_targets(
            self.volume_session.level_data,
            self.volume_session.level_info,
            count=count,
            seed=INTRO_SAMPLE_SEED,
        )
        origin, spacing = self.volume_session.world_frame()
        positions = intro_world_positions(
            flat, self.volume_session.shape, origin=origin, spacing=spacing
        )
        return positions, weights, flat

    def scalars(self):
        return self.volume_session.volume.mapper.GetInput().GetPointData().GetScalars()

    def half_diagonal(self):
        origin, spacing = self.volume_session.world_frame()
        del origin
        extent = (np.asarray(self.volume_session.shape) - 1) * np.asarray(spacing)
        return 0.5 * float(np.linalg.norm(extent))

    # -- 主窗口触发 -----------------------------------------------------
    def test_loading_new_data_plays_the_swarm_exactly_once(self):
        self.load_new_data()
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.overlay.frames), 1)
        # 真实体素不再被隐藏：逐体素揭示接管不透明度。
        self.assertTrue(self.volume_session.volume.GetVisibility())
        self.assertEqual(self.scalars().GetNumberOfComponents(), 2)
        self.assertTrue(self.session.intro_reveal_stats()["bound"])
        # 标志已被取走：同一次加载之后的普通刷新不会重播。
        self.analyzer._maybe_start_volume_intro()
        self.assertEqual(len(self.overlay.frames), 1)

    def test_ordinary_refresh_never_plays_the_swarm(self):
        self.analyzer._maybe_start_volume_intro()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        self.assertTrue(self.volume_session.volume.GetVisibility())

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
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)

    # -- 契约 -----------------------------------------------------------
    def test_particles_land_exactly_on_the_sampled_voxels(self):
        self.load_new_data()
        expected, weights, _flat = self.expected_targets(DEFAULT_POINTS)
        run = self.session._intro
        # 进度 1 的那一帧粒子已经全部淡出，宿主不再画它；落位契约直接向插件要。
        frame = self.plugin.volume_intro_frame(run.source, 1.0)
        np.testing.assert_allclose(frame.positions, expected, atol=1e-4)
        np.testing.assert_allclose(frame.scalars, weights, atol=1e-6)
        level_info = self.volume_session.level_info
        np.testing.assert_allclose(
            intro_rgba(frame.scalars, "magma", level_info),
            intro_rgba(weights, "magma", level_info),
            atol=1e-5,
        )
        self.assertAlmostEqual(frame.opacity, 1.0)
        self.assertAlmostEqual(frame.size, 1.0)
        self.assertEqual(frame.shape, "cube")
        self.assertEqual(frame.landing.shape, (expected.shape[0],))
        self.assertGreaterEqual(float(frame.landing.min()), REVEAL_START)
        self.assertLessEqual(float(frame.landing.max()), REVEAL_START + LANDING_SPAN)
        self.assertAlmostEqual(run.duration, DEFAULT_DURATION)

    def test_each_particle_lights_the_voxel_it_lands_on(self):
        self.load_new_data()
        run = self.session._intro
        reveal = RecordingReveal.created[-1]
        _positions, _weights, flat = self.expected_targets(DEFAULT_POINTS)
        target_index = vtk_flat_indices(flat, self.volume_session.shape)
        baseline = reveal.record["baseline"][target_index]
        # 目标体素按显示亮度抽样，基线不透明度都在可见阈值之上：全部参与揭示。
        self.assertTrue(np.all(baseline > 0.02))
        for progress in (0.6, 0.7, 0.8, 0.9):
            self.advance_to(progress)
            logged, alpha = self.reveal_log[-1]
            points = self.plugin.volume_intro_frame(run.source, logged)
            lit = alpha[target_index] / baseline
            np.testing.assert_allclose(
                lit,
                reveal_factor(logged, points.landing, INTRO_REVEAL_WIDTH),
                rtol=1e-4,
                atol=1e-5,
            )
            # 粒子与体素在同一段时间里交接：落位之后「粒子剩余亮度 + 体素点亮程度」
            # 恒等于整层不透明度。
            particle = self.session._intro_point_alpha(run, points, logged)
            settled = points.landing <= logged
            self.assertTrue(bool(settled.any()))
            np.testing.assert_allclose(
                lit[settled] + particle[settled] / run.landing_alpha[settled],
                points.opacity,
                atol=1e-3,
            )

    def test_reveal_keeps_up_with_the_particle_fade(self):
        self.load_new_data()
        run = self.session._intro
        landing = np.asarray(self.plugin.volume_intro_frame(run.source, 0.0).landing)
        samples = []
        for progress in np.linspace(0.58, 0.97, 12):
            self.advance_to(float(progress))
            self.assertTrue(self.session.intro_active)
            faded = float(np.mean(landing + INTRO_REVEAL_WIDTH <= progress))
            revealed = self.session.intro_reveal_stats()["revealed_fraction"]
            samples.append((faded, revealed))
        self.assertEqual([s[0] for s in samples], sorted(s[0] for s in samples))
        self.assertEqual([s[1] for s in samples], sorted(s[1] for s in samples))
        # 揭示与粒子淡出同步：差值不超过 10 个百分点（真实窗口验收用同一个阈值）。
        for faded, revealed in samples:
            self.assertLessEqual(abs(faded - revealed), 0.10)
        self.assertGreater(samples[-1][1], 0.9)

    def test_progress_one_reveals_every_visible_voxel_and_keeps_the_data(self):
        digest = hashlib.sha1(
            np.ascontiguousarray(self.volume_session.level_data).tobytes()
        ).hexdigest()
        self.load_new_data()
        reveal = RecordingReveal.created[-1]
        self.advance_to(1.0)
        self.assertFalse(self.session.intro_active)
        progress, alpha = self.reveal_log[-1]
        self.assertEqual(progress, 1.0)
        order = reveal.record["order"]
        np.testing.assert_allclose(
            alpha[order], reveal.record["baseline"][order], rtol=1e-6, atol=1e-6
        )
        self.assertEqual(self.overlay.cleared, 1)
        self.assertFalse(self.overlay.active)
        # 揭示通道摘掉后回到单分量渲染。
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        prop = self.volume_session.volume.GetProperty()
        self.assertEqual(prop.GetIndependentComponents(), 1)
        self.assertGreater(prop.GetScalarOpacity().GetSize(), 2)
        self.assertIsNone(self.volume_session._reveal)
        # 原始强度逐位不变。
        self.assertEqual(
            hashlib.sha1(
                np.ascontiguousarray(self.volume_session.level_data).tobytes()
            ).hexdigest(),
            digest,
        )

    def test_swarm_starts_outside_the_volume_and_converges(self):
        self.load_new_data()
        expected, _weights, _flat = self.expected_targets(DEFAULT_POINTS)
        run = self.session._intro

        def drift(progress):
            """每个粒子离自己目标体素的平均距离。"""
            frame = self.plugin.volume_intro_frame(run.source, progress)
            return float(np.mean(np.linalg.norm(frame.positions - expected, axis=1)))

        start = drift(0.0)
        middle = drift(0.5)
        late = drift(0.97)
        # 粒子从数据体外出发：开场离目标的距离超过数据体的半对角线。
        self.assertGreater(start, self.half_diagonal())
        # 中段收拢、末段落位：离目标的距离单调下降，进度 1 精确落位。
        self.assertGreater(start, middle)
        self.assertGreater(middle, late)
        self.assertLess(late, 0.05 * self.half_diagonal())
        self.assertEqual(drift(1.0), 0.0)
        # 第一帧画的就是插件给的全部粒子。
        first = self.plugin.volume_intro_frame(run.source, 0.0)
        np.testing.assert_allclose(self.overlay.last_positions, first.positions, atol=1e-4)
        self.assertEqual(self.overlay.last_positions.shape[0], run.source.point_count)

    # -- 面板与设置入口 -------------------------------------------------
    def test_replay_button_plays_the_swarm_again(self):
        panel = self.make_panel()
        self.load_new_data()
        self.assertEqual(len(self.overlay.frames), 1)
        panel.btn_replay.click()
        self.session._intro_timer.stop()
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.overlay.frames), 2)
        self.assertTrue(self.session.intro_reveal_stats()["bound"])

    def test_switch_off_stops_automatic_playback(self):
        panel = self.make_settings_panel()
        panel.switch_enabled.setChecked(False)
        self.assertEqual(self.plugin.volume_intro_point_count(), 0)
        self.load_new_data()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        # 关掉之后在设置里重新打开，仍然可以用外观页卡片手动重播。
        panel.switch_enabled.setChecked(True)
        self.make_panel().btn_replay.click()
        self.session._intro_timer.stop()
        self.assertTrue(self.session.intro_active)

    def test_slider_point_count_reaches_the_host_sampler(self):
        panel = self.make_settings_panel()
        panel._sliders["points"][0].setValue(5)  # 刻度 0.001 → 5000 个粒子
        self.assertEqual(self.plugin.volume_intro_point_count(), 5000)
        self.load_new_data()
        expected, _weights, _flat = self.expected_targets(5000)
        self.assertEqual(self.overlay.frames[0]["count"], expected.shape[0])
        self.assertEqual(expected.shape[0], 5000)

    def test_settings_entry_exposes_every_parameter(self):
        self.assertIn(PLUGIN_ID, self.session.settings_plugin_ids())
        self.session.restore_plugin_settings(PLUGIN_ID)
        panel = self.session.create_settings_panel(PLUGIN_ID)
        self.addCleanup(panel.deleteLater)
        self.assertIsNotNone(panel)
        self.assertEqual(
            sorted(panel._sliders),
            ["duration", "exit_duration", "magnet", "points", "size", "spread", "swirl"],
        )
        self.assertTrue(hasattr(panel, "switch_enabled"))
        self.assertTrue(hasattr(panel, "switch_exit"))
        self.assertTrue(hasattr(panel, "btn_reset"))
        self.assertFalse(hasattr(panel, "btn_replay"))
        # 外观页卡片只剩重播入口。
        card = self.make_panel()
        self.assertTrue(hasattr(card, "btn_replay"))
        self.assertFalse(hasattr(card, "switch_enabled"))
        self.assertFalse(hasattr(card, "_sliders"))

    def test_settings_entry_saves_defaults_and_discards_unsaved_edits(self):
        self.session.restore_plugin_settings(PLUGIN_ID)
        panel = self.session.create_settings_panel(PLUGIN_ID)
        panel._sliders["points"][0].setValue(5)
        panel._sliders["duration"][0].setValue(35)
        # 对话框里的改动立即对下一次入场生效。
        self.assertEqual(self.plugin.volume_intro_point_count(), 5000)
        state = self.session.plugin_settings_state(PLUGIN_ID)
        self.assertEqual(state["points"], 5000)
        self.assertAlmostEqual(state["duration"], 3.5)
        self.session.save_derived_defaults(PLUGIN_ID, state)
        self.assertEqual(self.session.derived_defaults(PLUGIN_ID)["points"], 5000)
        # 再改一次但不保存：关闭对话框后回到已保存的值。
        panel._sliders["points"][0].setValue(20)
        self.assertEqual(self.plugin.volume_intro_point_count(), 20000)
        self.close_settings_panel(panel)
        self.assertEqual(self.plugin.volume_intro_point_count(), 5000)
        self.assertAlmostEqual(self.plugin.volume_intro_duration(), 3.5)

    def test_saved_defaults_drive_the_next_intro(self):
        self.session.save_derived_defaults(PLUGIN_ID, {"points": 5000, "duration": 3.0})
        self.make_panel()  # 卡片挂载时载入已保存的默认值
        self.assertEqual(self.plugin.volume_intro_point_count(), 5000)
        self.assertAlmostEqual(self.plugin.volume_intro_duration(), 3.0)
        self.load_new_data()
        expected, _weights, _flat = self.expected_targets(5000)
        self.assertEqual(self.overlay.frames[0]["count"], expected.shape[0])
        self.assertEqual(expected.shape[0], 5000)

    def test_replay_button_reports_when_there_is_no_3d_view(self):
        panel = self.make_panel()
        window = make_window(self.volume_session, view_3d=False)
        window.settings = _MemorySettings()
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


class PlotterRenderHoldTests(unittest.TestCase):
    """加载路径的渲染抑制：新体数据接进管线到入场启动结束之间不出图。

    这段窗口里标量条、相机复位等辅助步骤会顺手 render 一次，而入场揭示通道挂上之前
    体素全部可见，于是入场第一帧之前会闪一下完整数据体。只统计「宿主有没有请求
    出图」，不绘制像素。
    """

    class _Stub:
        def __init__(self):
            self.calls = 0

        def render(self, *args, **kwargs):
            self.calls += 1
            return "drawn"

    def test_hold_suppresses_render_and_restores_the_class_method(self):
        plotter = self._Stub()
        with _hold_plotter_render(plotter):
            self.assertIsNone(plotter.render())
            self.assertEqual(plotter.calls, 0)
        self.assertNotIn("render", plotter.__dict__)
        self.assertEqual(plotter.render(), "drawn")
        self.assertEqual(plotter.calls, 1)

    def test_hold_restores_an_existing_instance_override(self):
        plotter = self._Stub()

        def _override(*args, **kwargs):
            return "override"

        plotter.render = _override
        with _hold_plotter_render(plotter):
            self.assertIsNone(plotter.render())
        self.assertIs(plotter.render, _override)
        self.assertEqual(plotter.render(), "override")
        self.assertEqual(plotter.calls, 0)

    def test_hold_restores_render_after_an_exception(self):
        plotter = self._Stub()
        with self.assertRaises(RuntimeError):
            with _hold_plotter_render(plotter):
                raise RuntimeError("boom")
        self.assertNotIn("render", plotter.__dict__)
        plotter.render()
        self.assertEqual(plotter.calls, 1)

    def test_hold_without_a_plotter_changes_nothing(self):
        with _hold_plotter_render(None):
            pass

    def test_hold_leaves_stubs_without_instance_dict_alone(self):
        class _Slotted:
            __slots__ = ("calls",)

            def __init__(self):
                self.calls = 0

            def render(self):
                self.calls += 1

        plotter = _Slotted()
        with _hold_plotter_render(plotter):
            plotter.render()
        self.assertEqual(plotter.calls, 1)

    def test_hold_covers_the_scalar_bar_and_camera_reset(self):
        plotter = pv.Plotter(off_screen=True, window_size=(64, 64))
        self.addCleanup(plotter.close)
        # 真实窗口里 plotter 已经显示过：标量条从这以后会自己出图。这里只翻状态、
        # 不绘制像素。
        plotter._on_first_render_request()
        self.assertFalse(plotter._first_time)
        calls = []

        def _counting(*args, **kwargs):
            calls.append(1)
            return None

        plotter.render = _counting

        session = VolumeRenderSession(plotter)
        with _hold_plotter_render(plotter):
            session.render(
                synthetic_volume(), LEVELS, "linear", show_axes=False, render=False
            )
            plotter.reset_camera()
        self.assertEqual(calls, [], "窗口内不应请求出图")

        # 同样的步骤不在窗口里就会出图：这两处确实是闪屏来源。
        before = len(calls)
        session.render(
            synthetic_volume(shape=(16, 16, 20)),
            LEVELS,
            "linear",
            show_axes=False,
            render=False,
        )
        self.assertGreaterEqual(len(calls) - before, 1, "标量条在窗口外会出图")
        before = len(calls)
        plotter.reset_camera()
        self.assertGreaterEqual(len(calls) - before, 1, "相机复位在窗口外会出图")


if __name__ == "__main__":
    unittest.main()
