# -*- coding: utf-8 -*-
"""宿主入场控制器（API 4）：开始、帧循环、降级、取消、重播与关闭。

插件走真实的安装与加载事务（合成包 + `install_package` + `PluginManager`），
体渲染会话、叠加层与时钟用 `tests.support.volume_intro` 里的替身：抽样、协议
校验、交接淡入与收尾都走真实实现，只有 VTK 绘制被替换，不需要 OpenGL。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

# 离屏平台必须在导入 Qt 之前定好。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from bandscope.extensions.api import (
    MAX_INTRO_DURATION,
    MAX_INTRO_POINTS,
    MIN_INTRO_DURATION,
    MIN_INTRO_POINTS,
    PluginContext,
)
from bandscope.extensions.plugin_host import (
    INTRO_FADE_EPSILON,
    INTRO_HANDOFF_MAX_SECONDS,
    INTRO_HANDOFF_MAX_SHARE,
    INTRO_HANDOFF_MIN_SECONDS,
    INTRO_SAMPLE_SEED,
    INTRO_SLOW_FRAME_LIMIT,
    INTRO_SLOW_FRAME_SECONDS,
    PluginSession,
    _intro_handoff_factor,
    _intro_handoff_start,
)
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    intro_world_positions,
    sample_intro_targets,
)
from tests.support.plugins import (
    INTRO_HOST_VERSION,
    install_synthetic,
    make_plugin_archive,
    manifest_payload,
)
from tests.support.volume_intro import (
    FakeClock,
    FakeOverlay,
    FakeVolumeSession,
    make_window,
    synthetic_volume,
)

# 宿主画第一帧时才导入渲染模块；提前导入，避免在假时钟下发生重量级导入。
from bandscope.rendering import volume_intro as _rendering_intro  # noqa: F401

PLUGIN_ID = "intro_probe"
REQUIRES_APP = ">=1.24.0,<2.0.0"

# ---------------------------------------------------------------------------
# 合成入场插件的入口源码：只实现协议钩子，行为由测试挑。
# ---------------------------------------------------------------------------

_FRAME_COOPERATIVE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            scalars=np.asarray(source.weights, dtype=np.float32),
            opacity=0.9,
            size=1.0,
            shape="cube",
        )
"""

_FRAME_RAISES_AT_ONCE = """
    def volume_intro_frame(self, source, progress):
        raise RuntimeError("boom")
"""

_FRAME_RAISES_LATE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        if progress >= 0.5:
            raise RuntimeError("boom")
        return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            scalars=np.asarray(source.weights, dtype=np.float32),
            opacity=0.9,
        )
"""

_FRAME_NONE_LATE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        if progress >= 0.5:
            return None
        return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            opacity=0.9,
        )
"""

_FRAME_INVALID_LATE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        positions = np.array(source.targets, dtype=np.float32, copy=True)
        if progress >= 0.5:
            positions[0, 0] = np.nan
        return VolumeIntroPoints(positions=positions, opacity=0.9)
"""

_ENTRY_TEMPLATE = """
import numpy as np

from bandscope.extensions.api import Plugin, VolumeIntroPoints


class Plugin(Plugin):
    def __init__(self):
        self.started = []
        self.progress = []
        self.finished = []

    def create_panel(self, host):
        return None

    def volume_intro_point_count(self):
        return {points}

    def volume_intro_duration(self):
        return {duration}
{frame}
    def on_volume_intro_started(self, source):
        self.started.append(source)

    def on_volume_intro_finished(self, source, *, completed):
        self.finished.append(bool(completed))
"""


def entry_source(*, points=300, duration=2.0, frame=_FRAME_COOPERATIVE):
    """按声明的点数、时长与帧行为生成一份入口源码。"""
    return _ENTRY_TEMPLATE.format(points=points, duration=duration, frame=frame)


class _SlowOverlay(FakeOverlay):
    """每帧绘制都要花时间：用推进假时钟代替真的等待。"""

    def __init__(self, clock, cost):
        super().__init__()
        self._clock = clock
        self._cost = float(cost)

    def show(self, positions, rgba, **kwargs):
        super().show(positions, rgba, **kwargs)
        self._clock.advance(self._cost)


class _HandoffSlowOverlay(FakeOverlay):
    """只有交接期间（真实体素已经显现）才画得慢的叠加层。"""

    def __init__(self, clock, volume, cost):
        super().__init__()
        self._clock = clock
        self._volume = volume
        self._cost = float(cost)

    def show(self, positions, rgba, **kwargs):
        super().show(positions, rgba, **kwargs)
        if self._volume.visible:
            self._clock.advance(self._cost)


class IntroSessionTestCase(unittest.TestCase):
    """装一个合成入场插件，并用替身搭出宿主会话。"""

    #: 子类可覆盖：入口源码（默认是协作式插件）。
    entry = None
    #: 子类可覆盖：体数据形状。
    volume_shape = (24, 24, 30)

    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.root = Path(self._root.name)
        self.manager = self._install(entry_source() if self.entry is None else self.entry)
        self.addCleanup(self.manager.shutdown)
        record = self.manager.record(PLUGIN_ID)
        self.assertIsNotNone(record, "合成入场插件没有装上")
        self.assertIsNotNone(record.instance, record.load_error)
        self.plugin = record.instance

        self.volume_session = FakeVolumeSession(
            synthetic_volume(self.volume_shape),
            origin=(1.0, 2.0, 3.0),
            spacing=(2.0, 1.0, 0.5),
        )
        self.window = make_window(self.volume_session)
        self.clock = FakeClock()
        self.overlay = self.make_overlay()
        self.session = PluginSession(
            self.window, manager=self.manager, intro_overlay=self.overlay
        )
        self._closed = False
        self.addCleanup(self._close_session)
        patcher = mock.patch(
            "bandscope.extensions.plugin_host.time.perf_counter", self.clock
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    # -- 搭建 -----------------------------------------------------------
    def make_overlay(self):
        return FakeOverlay()

    def _install(self, source):
        manifest = manifest_payload(
            PLUGIN_ID,
            api_version=4,
            requires_app=REQUIRES_APP,
            entry_point="entry:Plugin",
            capabilities=["volume_intro_overlay"],
        )
        archive = make_plugin_archive(
            self.root / "dist" / (PLUGIN_ID + ".bsplugin"),
            manifest=manifest,
            entry_source=source,
        )
        install_synthetic(archive, root=self.root, app_version=INTRO_HOST_VERSION)
        manager = PluginManager(app_version=INTRO_HOST_VERSION, root=self.root)
        manager.startup()
        return manager

    def _close_session(self):
        if not self._closed:
            self._closed = True
            self.session.shutdown()

    # -- 驱动 -----------------------------------------------------------
    def begin(self, plugin_id=""):
        """启动入场并停掉定时器：之后的帧由测试手动推进。"""
        started = self.session.begin_volume_intro(plugin_id)
        timer = self.session._intro_timer
        if timer is not None:
            timer.stop()
        return started

    def tick(self, seconds=0.0):
        if seconds:
            self.clock.advance(seconds)
        self.session._tick_volume_intro()

    def finish(self):
        """把时钟推过总时长，让入场完整结束。"""
        self.tick(MAX_INTRO_DURATION + 1.0)


class BeginTests(IntroSessionTestCase):
    def test_first_frame_is_drawn_before_begin_returns(self):
        self.assertTrue(self.begin())
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.overlay.frames), 1)
        self.assertEqual(self.plugin.progress, [0.0])
        # 入场期间真实体素隐藏，粒子接管画面。
        self.assertFalse(self.volume_session.volume.visible)
        # 三维视图的交互监听已就位。
        self.assertEqual(len(self.window.plotter.iren.observers), 1)

    def test_source_describes_the_rendered_volume(self):
        self.assertTrue(self.begin())
        source = self.plugin.started[0]
        shape = self.volume_session.shape
        self.assertEqual(source.plugin_id, PLUGIN_ID)
        self.assertEqual(source.shape, shape)
        self.assertEqual(source.full_shape, shape)
        self.assertEqual(
            source.data_bounds,
            tuple(value for axis in range(3) for value in (0, shape[axis] - 1)),
        )
        self.assertEqual(source.spacing, (2.0, 1.0, 0.5))
        self.assertEqual(source.origin, (1.0, 2.0, 3.0))
        self.assertEqual(source.max_points, MAX_INTRO_POINTS)
        self.assertEqual(source.point_count, 300)
        self.assertEqual(source.point_count, len(source.weights))
        self.assertEqual(source.point_count, self.overlay.frames[0]["count"])
        # 插件拿到的目标与权重是只读缓冲区。
        self.assertFalse(source.targets.flags.writeable)
        self.assertFalse(source.weights.flags.writeable)
        # 目标就是宿主按显示亮度抽样、再换算到场景坐标的体素。
        flat, weights = sample_intro_targets(
            self.volume_session.level_data,
            self.volume_session.level_info,
            count=300,
            seed=INTRO_SAMPLE_SEED,
        )
        np.testing.assert_array_equal(source.weights, weights)
        np.testing.assert_array_equal(
            source.targets,
            intro_world_positions(
                flat, shape, origin=(1.0, 2.0, 3.0), spacing=(2.0, 1.0, 0.5)
            ),
        )
        # 目标都落在数据体的场景包围盒里。
        low = np.asarray(source.origin, dtype=np.float64)
        high = low + (np.asarray(shape) - 1) * np.asarray(source.spacing)
        self.assertTrue(np.all(source.targets >= low - 1e-5))
        self.assertTrue(np.all(source.targets <= high + 1e-5))

    def test_same_data_gives_the_same_targets(self):
        self.assertTrue(self.begin())
        first = self.plugin.started[0]
        self.session.cancel_volume_intro()
        self.assertTrue(self.begin())
        second = self.plugin.started[1]
        self.assertNotEqual(first.source_token, second.source_token)
        np.testing.assert_array_equal(first.targets, second.targets)
        np.testing.assert_array_equal(first.weights, second.weights)

    def test_no_intro_plugin_means_no_overlay(self):
        empty_root = self.root / "empty"
        empty_root.mkdir()
        manager = PluginManager(app_version=INTRO_HOST_VERSION, root=empty_root)
        manager.startup()
        self.addCleanup(manager.shutdown)
        session = PluginSession(self.window, manager=manager, intro_overlay=self.overlay)
        self.addCleanup(session.shutdown)
        self.assertFalse(session.begin_volume_intro())
        self.assertFalse(session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertTrue(self.volume_session.volume.visible)

    def test_explicit_plugin_id_must_declare_the_capability(self):
        self.assertFalse(self.begin("no_such_plugin"))
        self.assertEqual(self.overlay.frames, [])
        self.assertTrue(self.volume_session.volume.visible)

    def test_missing_or_inactive_volume_session_is_refused(self):
        self.window.volume_session = None
        self.assertFalse(self.begin())
        self.window.volume_session = self.volume_session
        self.volume_session.active = False
        self.assertFalse(self.begin())
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.plugin.started, [])
        self.assertTrue(self.volume_session.volume.visible)


class NoPointsTests(IntroSessionTestCase):
    entry = entry_source(points=0)

    def test_a_plugin_that_declares_no_points_does_not_start(self):
        self.assertFalse(self.begin())
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.plugin.started, [])
        self.assertTrue(self.volume_session.volume.visible)


class MinimumClampTests(IntroSessionTestCase):
    entry = entry_source(points=10, duration=0.01)

    def test_small_declarations_are_raised_to_the_protocol_minimum(self):
        self.assertTrue(self.begin())
        source = self.plugin.started[0]
        self.assertEqual(source.point_count, MIN_INTRO_POINTS)
        self.assertEqual(self.overlay.frames[0]["count"], MIN_INTRO_POINTS)
        # 时长被抬到 0.2 秒：一半时进度正好一半。
        self.tick(MIN_INTRO_DURATION * 0.5)
        self.assertAlmostEqual(self.plugin.progress[-1], 0.5, places=6)
        self.tick(MIN_INTRO_DURATION * 0.5)
        self.assertAlmostEqual(self.plugin.progress[-1], 1.0, places=6)


class MaximumCapTests(IntroSessionTestCase):
    entry = entry_source(points=10 ** 9, duration=999.0)
    volume_shape = (60, 60, 60)

    def test_large_declarations_are_capped(self):
        self.assertTrue(self.begin())
        source = self.plugin.started[0]
        self.assertEqual(source.point_count, MAX_INTRO_POINTS)
        self.assertEqual(self.overlay.frames[0]["count"], MAX_INTRO_POINTS)
        # 时长被压到 10 秒：9.9 秒时还没结束，10 秒时进度到 1。
        self.tick(MAX_INTRO_DURATION * 0.99)
        self.assertLess(self.plugin.progress[-1], 1.0)
        self.tick(MAX_INTRO_DURATION * 0.01)
        self.assertAlmostEqual(self.plugin.progress[-1], 1.0, places=6)


class FrameLoopTests(IntroSessionTestCase):
    def test_progress_follows_elapsed_time(self):
        self.assertTrue(self.begin())
        self.tick(0.5)
        self.tick(0.5)
        self.tick(1.0)
        np.testing.assert_allclose(self.plugin.progress, [0.0, 0.25, 0.5, 1.0])
        # 进度 1 的那一帧叠加层已经淡到看不见：不再绘制，入场随即结束。
        self.assertEqual(len(self.overlay.frames), 3)
        self.assertFalse(self.session.intro_active)

    def test_frames_carry_the_plugin_shape_size_and_opacity(self):
        self.assertTrue(self.begin())
        self.tick(0.4)
        frame = self.overlay.frames[-1]
        source = self.plugin.started[0]
        self.assertEqual(frame["count"], source.point_count)
        self.assertEqual(frame["rgba"], source.point_count)
        self.assertAlmostEqual(frame["opacity"], 0.9)
        self.assertAlmostEqual(frame["size"], 1.0)
        self.assertEqual(frame["shape"], "cube")

    def test_tick_after_the_end_is_harmless(self):
        self.assertTrue(self.begin())
        self.finish()
        frames = len(self.overlay.frames)
        self.tick(0.5)
        self.assertEqual(len(self.overlay.frames), frames)
        self.assertEqual(self.plugin.finished, [True])


class _TimelineMixin:
    """按进度驱动假时钟：``begin_run`` 记下开始时刻，``advance_to`` 拨到指定进度。"""

    #: 合成插件声明的时长（秒）。
    DURATION = 2.0

    def setUp(self):
        super().setUp()
        self.start = _intro_handoff_start(self.DURATION)
        self._started_at = None

    def begin_run(self):
        self._started_at = self.clock.now
        self.assertTrue(self.begin())

    def advance_to(self, progress):
        elapsed = self.clock.now - self._started_at
        self.tick(max(0.0, self.DURATION * float(progress) - elapsed))

    def unit_distance(self):
        return self.volume_session.volume.GetProperty().GetScalarOpacityUnitDistance()

    def enter_handoff(self):
        """跑到交接窗口里：真实体素已经显现，但还没接管完。"""
        self.begin_run()
        self.advance_to(self.start + (1.0 - self.start) * 0.375)
        self.assertTrue(self.session.intro_active)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertGreater(self.unit_distance(), 1.0)


class HandoffWindowTests(unittest.TestCase):
    """交接窗口的纯函数：按比例取，并夹在秒数区间与时间线占比之间。"""

    def test_window_is_a_share_of_the_timeline(self):
        # 2.2 秒：比例窗口 0.704 秒落在 0.35–1.2 秒之间。
        self.assertAlmostEqual(_intro_handoff_start(2.2), 1.0 - 0.32, places=6)

    def test_window_is_clamped_to_seconds(self):
        # 1 秒：比例窗口 0.32 秒抬到下限 0.35 秒。
        self.assertAlmostEqual(
            _intro_handoff_start(1.0), 1.0 - INTRO_HANDOFF_MIN_SECONDS, places=6
        )
        # 6 秒：比例窗口 1.92 秒压到上限 1.2 秒。
        self.assertAlmostEqual(
            _intro_handoff_start(6.0), 1.0 - INTRO_HANDOFF_MAX_SECONDS / 6.0, places=6
        )

    def test_window_never_takes_the_whole_timeline(self):
        # 0.2 秒：窗口最多占时间线的 0.9，留一点纯汇聚。
        self.assertAlmostEqual(
            _intro_handoff_start(0.2), 1.0 - INTRO_HANDOFF_MAX_SHARE, places=6
        )

    def test_factor_is_a_monotonic_smoothstep(self):
        start = _intro_handoff_start(2.0)
        self.assertEqual(_intro_handoff_factor(0.0, start), 0.0)
        self.assertEqual(_intro_handoff_factor(start, start), 0.0)
        self.assertEqual(_intro_handoff_factor(1.0, start), 1.0)
        samples = [
            _intro_handoff_factor(start + (1.0 - start) * index / 40, start)
            for index in range(41)
        ]
        self.assertEqual(samples, sorted(samples))
        self.assertLessEqual(max(b - a for a, b in zip(samples, samples[1:])), 0.1)


class HandoffTests(_TimelineMixin, IntroSessionTestCase):
    """交接：真实体素连续淡入、叠加层同步淡出，进度到 1 时入场结束。"""

    def test_volume_stays_hidden_and_untouched_before_the_handoff(self):
        self.begin_run()
        self.advance_to(self.start - 0.02)
        self.assertTrue(self.session.intro_active)
        self.assertFalse(self.volume_session.volume.visible)
        self.assertEqual(self.unit_distance(), 1.0)
        # 交接开始前，叠加层完全按插件给的不透明度画。
        self.assertAlmostEqual(self.overlay.frames[-1]["opacity"], 0.9)

    def test_handoff_cross_fades_the_volume_and_the_overlay(self):
        self.begin_run()
        self.advance_to(self.start - 0.01)
        samples = []
        steps = 40
        for index in range(1, steps):
            self.advance_to(self.start + (1.0 - self.start) * index / steps)
            self.assertTrue(self.session.intro_active)
            if not self.volume_session.volume.visible:
                # 淡入因子还太小：体素继续藏着，单位距离不许动。
                self.assertEqual(self.unit_distance(), 1.0)
                continue
            samples.append(
                (1.0 / self.unit_distance(), self.overlay.frames[-1]["opacity"])
            )
        self.assertGreaterEqual(len(samples), steps - 3)
        for (previous_factor, previous_opacity), (factor, opacity) in zip(samples, samples[1:]):
            # 真实体素越来越实，叠加层越来越淡，而且每一步都很小。
            self.assertGreater(factor, previous_factor)
            self.assertLess(opacity, previous_opacity)
            self.assertLessEqual(factor - previous_factor, 0.1)
        self.assertTrue(all(INTRO_FADE_EPSILON < factor <= 1.0 for factor, _ in samples))
        self.assertTrue(all(0.0 < opacity < 0.9 for _, opacity in samples))

    def test_intro_finishes_at_progress_one_with_the_volume_restored(self):
        self.begin_run()
        self.advance_to(0.8)
        self.assertTrue(self.session.intro_active)
        self.assertGreater(self.unit_distance(), 1.0)
        frames = len(self.overlay.frames)
        self.advance_to(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertEqual(len(self.plugin.started), 1)
        self.assertEqual(self.plugin.finished, [True])
        self.assertEqual(self.overlay.cleared, 1)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.unit_distance(), 1.0)
        self.assertEqual(self.window.plotter.iren.observers, {})
        # 最后一帧叠加层已经淡到看不见：不再绘制。
        self.assertEqual(len(self.overlay.frames), frames)

    def test_interaction_during_the_handoff_restores_the_volume(self):
        self.enter_handoff()
        _event, callback = next(iter(self.window.plotter.iren.observers.values()))
        callback()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.unit_distance(), 1.0)

    def test_scene_rebuild_during_the_handoff_restores_the_volume(self):
        self.enter_handoff()
        self.volume_session.rebuild_count += 1
        self.tick()
        self.assertFalse(self.session.intro_active)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.unit_distance(), 1.0)

    def test_shutdown_during_the_handoff_restores_the_volume(self):
        self.enter_handoff()
        self.session.shutdown()
        self._closed = True
        self.assertFalse(self.session.intro_active)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.unit_distance(), 1.0)

    def test_session_changing_the_unit_distance_mid_intro_is_respected(self):
        self.begin_run()
        self.advance_to(0.8)
        # 体渲染会话自己改了单位距离（重算样式、局部增强）：宿主认它当新基准。
        self.volume_session.volume.GetProperty().SetScalarOpacityUnitDistance(2.0)
        self.advance_to(0.9)
        factor = _intro_handoff_factor(0.9, self.start)
        self.assertAlmostEqual(self.unit_distance(), 2.0 / factor, places=9)
        self.advance_to(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.unit_distance(), 2.0)


class HandoffFallbackTests(_TimelineMixin, IntroSessionTestCase):
    """拿不到体属性时退回交接中点的二值显现，而不是崩掉。"""

    class _BareVolume:
        """没有体属性的体渲染 actor。"""

        def __init__(self):
            self.visible = True

        def SetVisibility(self, value):
            self.visible = bool(value)

    def setUp(self):
        super().setUp()
        self.volume_session.volume = self._BareVolume()
        self.begin_run()

    def test_volume_appears_at_the_middle_of_the_handoff(self):
        self.advance_to(self.start + (1.0 - self.start) * 0.4)
        self.assertFalse(self.volume_session.volume.visible)
        self.advance_to(self.start + (1.0 - self.start) * 0.6)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertTrue(self.session.intro_active)
        self.advance_to(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.plugin.finished, [True])


class HandoffSlowMachineTests(_TimelineMixin, IntroSessionTestCase):
    """交接期间帧变慢不触发立方体 → 点精灵降级：换形状本身就是一次跳变。"""

    def make_overlay(self):
        return _HandoffSlowOverlay(
            self.clock, self.volume_session.volume, INTRO_SLOW_FRAME_SECONDS * 2
        )

    def test_slow_frames_during_the_handoff_keep_the_cube_shape(self):
        self.begin_run()
        self.advance_to(self.start - 0.02)
        ticks = 0
        while self.session.intro_active and ticks < 20:
            self.tick()
            ticks += 1
            if (self.clock.now - self._started_at) / self.DURATION >= 0.9:
                break
        shapes = [frame["shape"] for frame in self.overlay.frames]
        self.assertEqual(set(shapes), {"cube"})
        self.assertGreaterEqual(ticks, INTRO_SLOW_FRAME_LIMIT)


class ImmediateFailureTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_RAISES_AT_ONCE)

    def test_a_raising_first_frame_leaves_nothing_running(self):
        # 第一帧就抛：宿主在 begin 里已经收尾，如实报告没有在播放。
        self.assertFalse(self.begin())
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.overlay.cleared, 1)
        self.assertEqual(self.window.plotter.iren.observers, {})
        message = self.session.errors()[PLUGIN_ID]
        self.assertIn("入场帧生成失败", message)
        self.assertIn("boom", message)


class LateFailureTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_RAISES_LATE)

    def test_a_raising_frame_ends_the_intro_and_is_reported(self):
        self.assertTrue(self.begin())
        self.tick(1.0)  # 进度 0.5：这一帧抛错
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.overlay.cleared, 1)
        self.assertEqual(self.window.plotter.iren.observers, {})
        self.assertIn("boom", self.session.errors()[PLUGIN_ID])


class SilentFrameTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_NONE_LATE)

    def test_a_frame_that_returns_none_ends_the_intro_without_an_error(self):
        self.assertTrue(self.begin())
        self.tick(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.volume_session.volume.visible)
        self.assertNotIn(PLUGIN_ID, self.session.errors())
        # 交回 None 的那一帧没有被画出去。
        self.assertEqual(len(self.overlay.frames), 1)


class InvalidFrameTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_INVALID_LATE)

    def test_invalid_points_never_reach_the_overlay(self):
        self.assertTrue(self.begin())
        self.tick(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.volume_session.volume.visible)
        self.assertIn("入场点集无效", self.session.errors()[PLUGIN_ID])
        # 非法那一帧没有被画出去。
        self.assertEqual(len(self.overlay.frames), 1)


class SlowMachineTests(IntroSessionTestCase):
    def make_overlay(self):
        return _SlowOverlay(self.clock, INTRO_SLOW_FRAME_SECONDS * 2)

    def test_three_slow_cube_frames_switch_to_points(self):
        self.assertTrue(self.begin())
        for _ in range(INTRO_SLOW_FRAME_LIMIT):
            self.tick()
        shapes = [frame["shape"] for frame in self.overlay.frames]
        self.assertEqual(
            shapes[:INTRO_SLOW_FRAME_LIMIT], ["cube"] * INTRO_SLOW_FRAME_LIMIT
        )
        self.assertEqual(shapes[INTRO_SLOW_FRAME_LIMIT], "point")
        # 降级只改形状：点数不变，动画继续。
        self.assertEqual(
            self.overlay.frames[-1]["count"], self.plugin.started[0].point_count
        )
        self.assertTrue(self.session.intro_active)


class FastMachineTests(IntroSessionTestCase):
    def test_fast_frames_keep_cubes(self):
        self.assertTrue(self.begin())
        for _ in range(INTRO_SLOW_FRAME_LIMIT + 2):
            self.tick(0.01)
        self.assertEqual({frame["shape"] for frame in self.overlay.frames}, {"cube"})


class CancelTests(IntroSessionTestCase):
    def _running(self):
        self.assertTrue(self.begin())
        self.tick(0.2)
        self.assertTrue(self.session.intro_active)
        self.assertFalse(self.volume_session.volume.visible)

    def test_interaction_in_the_3d_view_skips_the_animation(self):
        self._running()
        observers = self.window.plotter.iren.observers
        event, callback = next(iter(observers.values()))
        self.assertEqual(event, "StartInteractionEvent")
        callback()
        self.assertFalse(self.session.intro_active)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.plugin.finished, [False])
        self.assertEqual(observers, {})
        self.assertEqual(self.overlay.cleared, 1)

    def test_leaving_the_3d_view_cancels(self):
        self._running()
        self.session.notify_context(PluginContext(view="2d"))
        self.assertFalse(self.session.intro_active)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.plugin.finished, [False])

    def test_staying_in_the_3d_view_keeps_playing(self):
        self._running()
        self.session.notify_context(PluginContext(view="3d"))
        self.assertTrue(self.session.intro_active)

    def test_scene_rebuild_cancels(self):
        self._running()
        self.volume_session.rebuild_count += 1
        self.tick()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.volume_session.volume.visible)

    def test_data_update_cancels(self):
        self._running()
        self.volume_session.data_update_count += 1
        self.tick()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])

    def test_inactive_volume_session_cancels(self):
        self._running()
        self.volume_session.active = False
        self.tick()
        self.assertFalse(self.session.intro_active)
        self.assertTrue(self.volume_session.volume.visible)
        self.assertEqual(self.plugin.finished, [False])

    def test_reset_panel_state_cancels(self):
        self._running()
        self.session.reset_panel_state()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])

    def test_reset_for_new_data_cancels(self):
        self._running()
        self.session.reset_for_new_data()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])

    def test_shutdown_cancels(self):
        self._running()
        self.session.shutdown()
        self._closed = True
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.volume_session.volume.visible)

    def test_cancel_without_a_running_intro_is_harmless(self):
        self.session.cancel_volume_intro()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.cleared, 0)
        self.assertTrue(self.volume_session.volume.visible)


class ReplayTests(IntroSessionTestCase):
    def test_replay_starts_a_new_run_on_the_same_targets(self):
        self.assertTrue(self.begin())
        first = self.plugin.started[0]
        self.finish()
        self.assertFalse(self.session.intro_active)
        self.assertTrue(self.session.replay_volume_intro())
        self.session._intro_timer.stop()
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.plugin.started), 2)
        second = self.plugin.started[1]
        self.assertNotEqual(first.source_token, second.source_token)
        np.testing.assert_array_equal(first.targets, second.targets)

    def test_replay_while_playing_restarts_instead_of_stacking(self):
        self.assertTrue(self.begin())
        self.tick(0.2)
        self.assertTrue(self.session.replay_volume_intro())
        self.session._intro_timer.stop()
        self.assertEqual(len(self.plugin.started), 2)
        # 上一次入场先被取消，再从头开始：插件只收到一次「未完成」收尾。
        self.assertEqual(self.plugin.finished, [False])
        self.assertTrue(self.session.intro_active)
        self.assertEqual(self.plugin.progress[-1], 0.0)

    def test_replay_needs_the_3d_view(self):
        window = make_window(self.volume_session, view_3d=False)
        session = PluginSession(window, manager=self.manager, intro_overlay=self.overlay)
        self.addCleanup(session.shutdown)
        self.assertFalse(session.replay_volume_intro())
        self.assertEqual(self.overlay.frames, [])

    def test_panel_bridge_replays_for_its_own_plugin(self):
        self.assertTrue(self.session.host_for(PLUGIN_ID).replay_volume_intro())
        self.session._intro_timer.stop()
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.plugin.started), 1)

    def test_bridge_of_another_plugin_is_refused(self):
        self.assertFalse(self.session.host_for("other_plugin").replay_volume_intro())
        self.assertEqual(self.overlay.frames, [])


if __name__ == "__main__":
    unittest.main()
