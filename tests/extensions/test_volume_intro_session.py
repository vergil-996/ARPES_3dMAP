# -*- coding: utf-8 -*-
"""宿主入场控制器（API 5）：开始、帧循环、逐体素揭示、降级、取消、重播与关闭。

插件走真实的安装与加载事务（合成包 + `install_package` + `PluginManager`），
体渲染会话是真实的 `VolumeRenderSession`（离屏，只建场景、不绘制像素），叠加层与
时钟用 `tests.support.volume_intro` 里的替身：抽样、协议校验、到达场、逐体素揭示
与收尾都走生产实现，只有 OpenGL 绘制被替换，不需要显卡。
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
    INTRO_OVERLAY_EPSILON,
    INTRO_REVEAL_WIDTH,
    INTRO_SAMPLE_SEED,
    INTRO_SETTLE_SPAN,
    INTRO_SLOW_FRAME_LIMIT,
    INTRO_SLOW_FRAME_SECONDS,
    PluginSession,
    _intro_equivalent_opacity,
    _intro_landing_settle,
    _intro_particle_fade,
)
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    intro_world_positions,
    reveal_factor,
    sample_intro_targets,
)
from bandscope.rendering.render_core import VolumeReveal
from tests.support.plugins import (
    INTRO_HOST_VERSION,
    install_synthetic,
    make_plugin_archive,
    manifest_payload,
)
from tests.support.volume_intro import (
    LEVELS,
    FakeClock,
    FakeOverlay,
    FakeViewSurfaces,
    RecordingReveal,
    attach_multiview,
    make_volume_session,
    make_window,
    synthetic_volume,
)

# 宿主画第一帧时才导入渲染模块；提前导入，避免在假时钟下发生重量级导入。
from bandscope.rendering import volume_intro as _rendering_intro  # noqa: F401

PLUGIN_ID = "intro_probe"
REQUIRES_APP = ">=1.25.0,<2.0.0"

# ---------------------------------------------------------------------------
# 合成入场插件的入口源码：只实现协议钩子，行为由测试挑。
# ---------------------------------------------------------------------------

_LANDING = "np.linspace(0.55, 0.89, source.point_count).astype(np.float32)"

_FRAME_COOPERATIVE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            landing=""" + _LANDING + """,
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
            landing=""" + _LANDING + """,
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
            landing=""" + _LANDING + """,
            opacity=0.9,
        )
"""

_FRAME_INVALID_LATE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        positions = np.array(source.targets, dtype=np.float32, copy=True)
        if progress >= 0.5:
            positions[0, 0] = np.nan
        return VolumeIntroPoints(
            positions=positions,
            landing=""" + _LANDING + """,
            opacity=0.9,
        )
"""

_FRAME_NO_LANDING_LATE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        positions = np.asarray(source.targets, dtype=np.float32)
        if progress >= 0.5:
            return VolumeIntroPoints(positions=positions, opacity=0.9)
        return VolumeIntroPoints(
            positions=positions,
            landing=""" + _LANDING + """,
            opacity=0.9,
        )
"""

_FRAME_BAD_LANDING_LATE = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        positions = np.asarray(source.targets, dtype=np.float32)
        landing = """ + _LANDING + """
        if progress >= 0.5:
            landing = np.zeros(3, dtype=np.float32)
        return VolumeIntroPoints(positions=positions, landing=landing, opacity=0.9)
"""

_FRAME_WRONG_COUNT_FIRST = """
    def volume_intro_frame(self, source, progress):
        self.progress.append(float(progress))
        count = source.point_count - 1
        return VolumeIntroPoints(
            positions=np.asarray(source.targets[:count], dtype=np.float32),
            landing=np.linspace(0.55, 0.89, count).astype(np.float32),
            opacity=0.9,
        )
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




def _with_release_log(source):
    """给入口源码加上按实例记录 ``release()`` 的类属性。"""
    return source.replace(
        "class Plugin(Plugin):\n",
        "class Plugin(Plugin):\n    RELEASES = []\n\n",
        1,
    ).replace(
        "    def create_panel(self, host):\n        return None\n",
        "    def create_panel(self, host):\n        return None\n\n"
        "    def release(self):\n        type(self).RELEASES.append(self)\n",
        1,
    )


class _SlowOverlay(FakeOverlay):
    """每帧绘制都要花时间：用推进假时钟代替真的等待。"""

    def __init__(self, clock, cost):
        super().__init__()
        self._clock = clock
        self._cost = float(cost)

    def show(self, positions, rgba, **kwargs):
        super().show(positions, rgba, **kwargs)
        self._clock.advance(self._cost)


class IntroSessionTestCase(unittest.TestCase):
    """装一个合成入场插件，并用真实的体渲染会话搭出宿主会话。"""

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

        self.data = synthetic_volume(self.volume_shape)
        self.volume_session, self.plotter = make_volume_session(self.data)
        self.addCleanup(self.plotter.close)
        self.window = make_window(self.volume_session)
        self.clock = FakeClock()
        self.overlay = self.make_overlay()
        self.session = PluginSession(
            self.window, manager=self.manager, intro_overlay=self.overlay
        )
        self._closed = False
        self.addCleanup(self._close_session)

        RecordingReveal.log = None
        RecordingReveal.created = []
        self.addCleanup(setattr, RecordingReveal, "log", None)
        self.addCleanup(setattr, RecordingReveal, "created", None)
        reveal_patcher = mock.patch(
            "bandscope.rendering.render_core.VolumeReveal", RecordingReveal
        )
        reveal_patcher.start()
        self.addCleanup(reveal_patcher.stop)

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
            api_version=5,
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

    def advance_to(self, progress):
        """把时钟拨到指定进度并跑一帧；进度 1 多给一点余量，保证这一帧收尾。"""
        run = self.session._intro
        self.assertIsNotNone(run, "入场没有在播放")
        elapsed = self.clock.now - run.started_at
        target = run.duration * float(progress)
        self.tick(max(0.0, target - elapsed) + (1e-6 if progress >= 1.0 else 0.0))

    # -- 接线断言 -------------------------------------------------------
    def scalars(self):
        return self.volume_session.volume.mapper.GetInput().GetPointData().GetScalars()

    def assert_revealing(self):
        """二分量揭示通道正在接管体渲染。"""
        self.assertEqual(self.scalars().GetNumberOfComponents(), 2)
        prop = self.volume_session.volume.GetProperty()
        self.assertEqual(prop.GetIndependentComponents(), 0)
        self.assertIsNotNone(self.volume_session._reveal)

    def assert_single_component(self):
        """揭示通道已摘掉：mapper 回到单分量网格，不透明度折线回到「强度 → 不透明度」。"""
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        prop = self.volume_session.volume.GetProperty()
        self.assertEqual(prop.GetIndependentComponents(), 1)
        self.assertGreater(prop.GetScalarOpacity().GetSize(), 2)
        self.assertIsNone(self.volume_session._reveal)


class BeginTests(IntroSessionTestCase):
    def test_first_frame_is_drawn_before_begin_returns(self):
        self.assertTrue(self.begin())
        self.assertTrue(self.session.intro_active)
        self.assertEqual(len(self.overlay.frames), 1)
        self.assertEqual(self.plugin.progress, [0.0])
        # 叠加层按本次入场的粒子总数决定形状与网格容量。
        self.assertEqual(self.overlay.frames[0]["total"], 300)
        # 真实体素不再被隐藏：逐体素揭示接管不透明度，体积 actor 始终可见。
        self.assertTrue(self.volume_session.volume.GetVisibility())
        self.assert_revealing()
        stats = self.session.intro_reveal_stats()
        self.assertTrue(stats["bound"])
        self.assertGreater(stats["visible_voxels"], 0)
        self.assertEqual(stats["revealed_fraction"], 0.0)
        # 三维视图的交互监听已就位。
        self.assertEqual(len(self.window.plotter.iren.observers), 1)

    def test_clock_starts_after_the_first_frame_is_drawn(self):
        """一次性准备（绑定到达场 + 画第一帧）花掉的时间不占动画时长。"""
        self.session._intro_overlay = _SlowOverlay(self.clock, 0.5)
        self.assertTrue(self.begin())
        run = self.session._intro
        # 插件只在预演帧被问过一次（进度 0），第一帧画完之后时钟才从那一刻开始走。
        self.assertEqual(self.plugin.progress, [0.0])
        self.assertEqual(run.started_at, self.clock.now)
        self.assertAlmostEqual(run.preroll_ms, 500.0, places=6)
        stats = self.session.intro_reveal_stats()
        self.assertEqual(stats["frames"], 0)
        self.assertAlmostEqual(stats["preroll_ms"], 500.0, places=6)
        # 预演帧之后的第一帧仍在进度 0：开头的动画没有被准备时间吃掉。
        self.tick()
        self.assertEqual(self.plugin.progress, [0.0, 0.0])
        self.assertEqual(self.session.intro_reveal_stats()["frames"], 1)

    def test_source_describes_the_rendered_volume(self):
        self.assertTrue(self.begin())
        source = self.plugin.started[0]
        shape = self.volume_session.shape
        origin, spacing = self.volume_session.world_frame()
        self.assertEqual(source.plugin_id, PLUGIN_ID)
        self.assertEqual(source.shape, shape)
        self.assertEqual(source.full_shape, shape)
        self.assertEqual(
            source.data_bounds,
            tuple(value for axis in range(3) for value in (0, shape[axis] - 1)),
        )
        self.assertEqual(source.spacing, spacing)
        self.assertEqual(source.origin, origin)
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
            intro_world_positions(flat, shape, origin=origin, spacing=spacing),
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
        self.assert_single_component()

    def test_explicit_plugin_id_must_declare_the_capability(self):
        self.assertFalse(self.begin("no_such_plugin"))
        self.assertEqual(self.overlay.frames, [])
        self.assert_single_component()

    def test_missing_or_inactive_volume_session_is_refused(self):
        self.window.volume_session = None
        self.assertFalse(self.begin())
        self.window.volume_session = self.volume_session
        self.volume_session.clear()
        self.assertFalse(self.begin())
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.plugin.started, [])
        self.assertIsNone(self.volume_session._reveal)


class NoPointsTests(IntroSessionTestCase):
    entry = entry_source(points=0)

    def test_a_plugin_that_declares_no_points_does_not_start(self):
        self.assertFalse(self.begin())
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.plugin.started, [])
        self.assert_single_component()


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
    volume_shape = (100, 100, 60)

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
        self.assertFalse(self.session.intro_active)


class FrameLoopTests(IntroSessionTestCase):
    def test_progress_follows_elapsed_time(self):
        self.assertTrue(self.begin())
        self.tick(0.5)
        self.tick(0.5)
        self.tick(1.0)
        np.testing.assert_allclose(self.plugin.progress, [0.0, 0.25, 0.5, 1.0])
        # 进度 1 的那一帧粒子已经全部落位并淡出：不再绘制，入场随即结束。
        self.assertEqual(len(self.overlay.frames), 3)
        self.assertFalse(self.session.intro_active)

    def test_tick_after_the_end_is_harmless(self):
        self.assertTrue(self.begin())
        self.finish()
        frames = len(self.overlay.frames)
        self.tick(0.5)
        self.assertEqual(len(self.overlay.frames), frames)
        self.assertEqual(self.plugin.finished, [True])


class PerPointAlphaTests(IntroSessionTestCase):
    def test_flight_uses_the_plugin_opacity(self):
        self.assertTrue(self.begin())
        rgba = self.overlay.last_rgba
        self.assertEqual(rgba.shape[0], self.plugin.started[0].point_count)
        np.testing.assert_allclose(rgba[:, 3], 0.9, rtol=0, atol=1e-6)
        # 整层不透明度恒为 1：淡出由逐点 alpha 完成。
        self.assertAlmostEqual(self.overlay.frames[-1]["opacity"], 1.0)
        self.assertEqual(self.overlay.frames[-1]["shape"], "cube")

    def test_particles_fade_out_after_landing(self):
        self.assertTrue(self.begin())
        run = self.session._intro
        landing = np.linspace(0.55, 0.89, run.source.point_count)
        counts = []
        for progress in (0.6, 0.7, 0.8, 0.9):
            self.advance_to(progress)
            points = self.plugin.volume_intro_frame(run.source, progress)
            expected = self.session._intro_point_alpha(run, points, progress)
            alive = expected > INTRO_OVERLAY_EPSILON
            self.assertTrue(bool(alive.any()))
            self.assertEqual(self.overlay.last_positions.shape[0], int(alive.sum()))
            np.testing.assert_allclose(
                self.overlay.last_rgba[:, 3], expected[alive], rtol=1e-6, atol=1e-7
            )
            # 落位后已经淡出的粒子不再进显卡。
            self.assertTrue(np.all(landing[alive] > progress - INTRO_REVEAL_WIDTH))
            counts.append(int(alive.sum()))
        self.assertEqual(counts, sorted(counts, reverse=True))
        self.assertLess(counts[-1], run.source.point_count)
        # 进度 1：全部落位并淡出，叠加层撤掉。
        self.advance_to(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertFalse(self.overlay.active)
        self.assertEqual(self.overlay.cleared, 1)


class RevealTests(IntroSessionTestCase):
    def setUp(self):
        super().setUp()
        RecordingReveal.log = []
        self.reveal_log = RecordingReveal.log

    def test_voxels_stay_dark_until_particles_land(self):
        self.assertTrue(self.begin())
        reveal = RecordingReveal.created[-1]
        order = reveal.record["order"]
        arrival = reveal.record["arrival"]
        self.assertGreater(order.size, 0)
        self.assertTrue(np.all(arrival >= 0.55 - 1e-6))
        self.assertTrue(np.all(arrival <= 1.0 - INTRO_REVEAL_WIDTH + 1e-6))
        self.assertTrue(np.all(np.diff(arrival) >= 0))
        self.advance_to(0.5)
        self.assertTrue(np.all(reveal.alpha()[order] == 0.0))
        self.assertEqual(self.session.intro_reveal_stats()["revealed_fraction"], 0.0)

    def test_voxel_alpha_follows_the_arrival_field(self):
        self.assertTrue(self.begin())
        reveal = RecordingReveal.created[-1]
        order = reveal.record["order"]
        arrival = reveal.record["arrival"]
        baseline = reveal.record["baseline"]
        for progress in (0.6, 0.72, 0.85, 0.94):
            self.advance_to(progress)
            logged, alpha = self.reveal_log[-1]
            expected = baseline[order] * reveal_factor(
                logged, arrival, INTRO_REVEAL_WIDTH
            )
            np.testing.assert_allclose(alpha[order], expected, rtol=1e-5, atol=1e-6)
            # 还没到达的体素保持不可见。
            pending = arrival > logged
            self.assertTrue(np.all(alpha[order][pending] == 0.0))
            self.assertTrue(np.all(alpha[order][~pending] > 0.0))

    def test_reveal_keeps_up_with_the_particle_fade(self):
        self.assertTrue(self.begin())
        landing = np.linspace(0.55, 0.89, 300)
        samples = []
        for progress in np.linspace(0.58, 0.97, 12):
            self.advance_to(float(progress))
            self.assertTrue(self.session.intro_active)
            faded = float(np.mean(landing + INTRO_REVEAL_WIDTH <= progress))
            revealed = self.session.intro_reveal_stats()["revealed_fraction"]
            samples.append((faded, revealed))
        self.assertEqual([s[0] for s in samples], sorted(s[0] for s in samples))
        self.assertEqual([s[1] for s in samples], sorted(s[1] for s in samples))
        # 体素点亮紧跟粒子淡出：只差「离最近粒子的距离」那一项（最多 0.05 的
        # 时间线，折算成比例是 0.05 / 0.34）。
        for faded, revealed in samples:
            self.assertLessEqual(abs(faded - revealed), 0.05 / 0.34 + 1e-6)
        self.assertGreater(samples[-1][1], 0.9)

    def test_progress_one_reveals_every_visible_voxel(self):
        self.assertTrue(self.begin())
        reveal = RecordingReveal.created[-1]
        self.advance_to(1.0)
        self.assertFalse(self.session.intro_active)
        progress, alpha = self.reveal_log[-1]
        self.assertEqual(progress, 1.0)
        order = reveal.record["order"]
        np.testing.assert_allclose(
            alpha[order], reveal.record["baseline"][order], rtol=1e-6, atol=1e-6
        )
        self.assertEqual(self.plugin.finished, [True])
        self.assert_single_component()
        self.assertEqual(self.overlay.cleared, 1)
        self.assertTrue(self.volume_session.volume.GetVisibility())
        self.assertEqual(self.window.plotter.iren.observers, {})
        # 原始强度逐位不变。
        np.testing.assert_array_equal(self.volume_session.level_data, self.data)

    def test_stats_report_the_running_reveal(self):
        self.assertIsNone(self.session.intro_reveal_stats())
        self.assertTrue(self.begin())
        self.tick(0.5)
        stats = self.session.intro_reveal_stats()
        self.assertTrue(stats["bound"])
        self.assertGreater(stats["visible_voxels"], 0)
        self.assertGreater(stats["landing_gain"], 0.0)
        # 预演帧不计入每帧耗时：开始播放之后只有这一帧。
        self.assertEqual(stats["frames"], 1)
        self.assertFalse(stats["force_points"])
        self.finish()
        self.assertIsNone(self.session.intro_reveal_stats())


class FlatBandCoexistenceTests(IntroSessionTestCase):
    """平带插件的 alpha 通道开着时，揭示只在它的结果上做乘法。"""

    def setUp(self):
        super().setUp()
        self.multiplier = np.full(self.volume_shape[2], 0.5)
        self.volume_session.render(
            self.data,
            LEVELS,
            "linear",
            show_axes=False,
            render=False,
            opacity_multiplier=self.multiplier,
        )
        self.channel = self.volume_session.alpha_channel
        self.assertIsNotNone(self.channel)

    def test_baseline_is_the_session_channel_and_finish_hands_it_back(self):
        self.assertTrue(self.begin())
        reveal = RecordingReveal.created[-1]
        np.testing.assert_array_equal(
            reveal.record["baseline"], self.channel.buffer[:, 1]
        )
        self.advance_to(0.8)
        alpha = reveal.alpha()[reveal.record["order"]]
        self.assertTrue(np.all(alpha <= self.channel.buffer[:, 1][reveal.record["order"]] + 1e-6))
        self.assertTrue(np.any(alpha > 0.0))
        self.advance_to(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertIs(self.volume_session.volume.mapper.GetInput(), self.channel.grid_alpha)
        self.assertEqual(
            self.volume_session.volume.GetProperty().GetIndependentComponents(), 0
        )
        self.assertIsNone(self.volume_session._reveal)

    def test_cancelling_keeps_the_session_channel_attached(self):
        self.assertTrue(self.begin())
        self.tick(0.4)
        self.session.cancel_volume_intro()
        self.assertIs(self.volume_session.volume.mapper.GetInput(), self.channel.grid_alpha)
        self.assertEqual(
            self.volume_session.volume.GetProperty().GetIndependentComponents(), 0
        )
        self.assertIsNone(self.volume_session._reveal)


class RevealUnavailableTests(IntroSessionTestCase):
    def test_a_volume_too_large_for_the_reveal_never_plays(self):
        with mock.patch("bandscope.extensions.plugin_host.INTRO_REVEAL_MAX_VOXELS", 1):
            self.assertFalse(self.begin())
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        # 插件已经准备过粒子：宿主必须告诉它这次没有播放。
        self.assertEqual(len(self.plugin.started), 1)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()

    def test_a_failing_reveal_channel_restores_the_wiring(self):
        class _Boom(VolumeReveal):
            def begin(self):
                super().begin()
                raise RuntimeError("boom")

        with mock.patch("bandscope.rendering.render_core.VolumeReveal", _Boom):
            self.assertFalse(self.begin())
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()


class ImmediateFailureTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_RAISES_AT_ONCE)

    def test_a_raising_first_frame_leaves_nothing_running(self):
        # 第一帧就抛：宿主在 begin 里已经收尾，如实报告没有在播放。
        self.assertFalse(self.begin())
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()
        # 一帧都没画过：没有叠加层要清。
        self.assertEqual(self.overlay.cleared, 0)
        self.assertFalse(self.overlay.active)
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
        self.assert_single_component()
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
        self.assert_single_component()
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
        self.assert_single_component()
        self.assertIn("入场点集无效", self.session.errors()[PLUGIN_ID])
        # 非法那一帧没有被画出去。
        self.assertEqual(len(self.overlay.frames), 1)


class MissingLandingTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_NO_LANDING_LATE)

    def test_a_frame_without_landing_ends_the_intro(self):
        self.assertTrue(self.begin())
        self.tick(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()
        self.assertIn("入场帧生成失败", self.session.errors()[PLUGIN_ID])
        self.assertEqual(len(self.overlay.frames), 1)


class BadLandingTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_BAD_LANDING_LATE)

    def test_a_landing_length_mismatch_is_refused(self):
        self.assertTrue(self.begin())
        self.tick(1.0)
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()
        message = self.session.errors()[PLUGIN_ID]
        self.assertIn("入场点集无效", message)
        self.assertIn("落位进度长度", message)
        self.assertEqual(len(self.overlay.frames), 1)


class WrongFirstFrameCountTests(IntroSessionTestCase):
    entry = entry_source(frame=_FRAME_WRONG_COUNT_FIRST)

    def test_a_first_frame_with_fewer_points_never_starts(self):
        # 第 0 帧的点数与顺序必须对应宿主抽样的目标体素，否则到达场无从建立。
        self.assertFalse(self.begin())
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()
        self.assertEqual(self.overlay.frames, [])
        message = self.session.errors()[PLUGIN_ID]
        self.assertIn("入场第 0 帧有 299 个点", message)


class SlowMachineTests(IntroSessionTestCase):
    def make_overlay(self):
        return _SlowOverlay(self.clock, INTRO_SLOW_FRAME_SECONDS * 2)

    def test_three_slow_cube_frames_switch_to_points(self):
        self.assertTrue(self.begin())
        # 预演帧要建网格，那一次不算慢帧；之后连续三帧动画帧都慢，才降级。
        for _ in range(INTRO_SLOW_FRAME_LIMIT + 1):
            self.tick()
        shapes = [frame["shape"] for frame in self.overlay.frames]
        self.assertEqual(
            shapes[: INTRO_SLOW_FRAME_LIMIT + 1],
            ["cube"] * (INTRO_SLOW_FRAME_LIMIT + 1),
        )
        self.assertEqual(shapes[INTRO_SLOW_FRAME_LIMIT + 1], "point")
        # 降级只改形状：点数不变，动画继续。
        self.assertEqual(
            self.overlay.frames[-1]["count"], self.plugin.started[0].point_count
        )
        self.assertTrue(self.session.intro_active)
        self.assertTrue(self.session.intro_reveal_stats()["force_points"])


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
        self.assert_revealing()

    def test_interaction_in_the_3d_view_skips_the_animation(self):
        self._running()
        observers = self.window.plotter.iren.observers
        event, callback = next(iter(observers.values()))
        self.assertEqual(event, "StartInteractionEvent")
        callback()
        self.assertFalse(self.session.intro_active)
        self.assert_single_component()
        self.assertEqual(self.plugin.finished, [False])
        self.assertEqual(observers, {})
        self.assertEqual(self.overlay.cleared, 1)

    def test_leaving_the_3d_view_cancels(self):
        self._running()
        self.session.notify_context(PluginContext(view="2d"))
        self.assertFalse(self.session.intro_active)
        self.assert_single_component()
        self.assertEqual(self.plugin.finished, [False])

    def test_staying_in_the_3d_view_keeps_playing(self):
        self._running()
        self.session.notify_context(PluginContext(view="3d"))
        self.assertTrue(self.session.intro_active)

    def test_scene_rebuild_cancels(self):
        self._running()
        self.volume_session.render(
            synthetic_volume((4, 4, 6)), LEVELS, "linear", show_axes=False, render=False
        )
        self.tick()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()

    def test_data_update_cancels(self):
        self._running()
        self.volume_session.render(
            synthetic_volume(self.volume_shape),
            LEVELS,
            "linear",
            show_axes=False,
            render=False,
            force_data=True,
        )
        self.tick()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()

    def test_inactive_volume_session_cancels(self):
        self._running()
        self.volume_session.clear()
        self.tick()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.plugin.finished, [False])
        self.assertIsNone(self.volume_session._reveal)

    def test_reset_panel_state_cancels(self):
        self._running()
        self.session.reset_panel_state()
        self.assertFalse(self.session.intro_active)
        self.assert_single_component()
        self.assertEqual(self.plugin.finished, [False])

    def test_reset_for_new_data_cancels(self):
        self._running()
        self.session.reset_for_new_data()
        self.assertFalse(self.session.intro_active)
        self.assert_single_component()
        self.assertEqual(self.plugin.finished, [False])

    def test_shutdown_cancels(self):
        self._running()
        self.session.shutdown()
        self._closed = True
        self.assertFalse(self.session.intro_active)
        self.assert_single_component()
        self.assertEqual(self.plugin.finished, [False])

    def test_cancel_without_a_running_intro_is_harmless(self):
        self.session.cancel_volume_intro()
        self.assertFalse(self.session.intro_active)
        self.assertEqual(self.overlay.cleared, 0)
        self.assert_single_component()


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


class MultiViewIntroTests(IntroSessionTestCase):
    """多视图：入场只画在启动时绑定的那套渲染面上，失焦只收旧视图。"""

    volume_shape = (16, 16, 20)

    def setUp(self):
        super().setUp()
        # 多视图里不能用注入的单例替身：每个视图要有自己的叠加层。
        self.session._intro_overlay = None
        self.first = FakeViewSurfaces("v1", self.volume_session)
        self.first.intro_overlay = self.overlay
        second_data = synthetic_volume(self.volume_shape)
        self.second_session, self.second_plotter = make_volume_session(second_data)
        self.addCleanup(self.second_plotter.close)
        self.second = FakeViewSurfaces("v2", self.second_session)
        self.second.intro_overlay = FakeOverlay()
        self.window = attach_multiview(self.window, self.first, self.second)
        self.session.window = self.window

    def _begin_on(self, surfaces):
        self.window.switch_view(surfaces)
        return self.begin()

    def test_a_second_view_plays_on_its_own_overlay(self):
        self.assertTrue(self._begin_on(self.first))
        first_run = self.session._intro
        self.assertIs(first_run.overlay, self.first.intro_overlay)
        self.assertGreater(len(self.first.intro_overlay.frames), 0)
        first_frames = len(self.first.intro_overlay.frames)
        self.session.cancel_volume_intro()

        self.assertTrue(self._begin_on(self.second))
        run = self.session._intro
        self.assertIsNotNone(run)
        self.assertIs(run.overlay, self.second.intro_overlay)
        self.assertIs(run.plotter, self.second.plotter)
        self.assertIs(run.volume_session, self.second_session)
        self.assertEqual(run.view_id, "v2")
        self.assertGreater(len(self.second.intro_overlay.frames), 0)
        # V1 的叠加层没有收到 V2 的任何一帧。
        self.assertEqual(len(self.first.intro_overlay.frames), first_frames)
        self.assertFalse(self.first.intro_overlay.active)

    def _assert_blur_cleans_the_old_view(self):
        self.assertTrue(self._begin_on(self.first))
        self.tick(0.2)
        run = self.session._intro
        self.assertIsNotNone(run)
        reveal = run.reveal
        self.assertTrue(reveal.active)

        # 切焦到 V2，随后宿主只取消 V1 那一套。
        self.window.switch_view(self.second)
        self.session.cancel_for_surfaces(self.first)

        self.assertIsNone(self.session._intro)
        self.assertIsNone(run.reveal)
        self.assertIsNone(run.overlay)
        self.assertNotIn(id(self.first.plotter), self.session._plotter_overlays)
        self.assertFalse(reveal.active)
        self.assertEqual(self.first.plotter.iren.observers, {})
        self.assertGreaterEqual(self.first.plotter.rendered, 1)
        self.assertTrue(self.first.volume_session.volume.GetVisibility())
        # V2 没有被碰过：没有观察者、没有粒子、也没有补绘。
        self.assertEqual(self.second.plotter.iren.observers, {})
        self.assertEqual(self.second.intro_overlay.frames, [])
        self.assertEqual(self.second.plotter.rendered, 0)

    def test_blur_to_a_3d_view_cleans_only_the_old_view(self):
        self._assert_blur_cleans_the_old_view()

    def test_blur_to_a_2d_view_cleans_only_the_old_view(self):
        self.second.volume_session = None
        self._assert_blur_cleans_the_old_view()


class RevealFunctionTests(unittest.TestCase):
    """揭示窗口的纯函数：粒子淡出、落位过渡与等效不透明度。"""

    def test_particle_fade_is_one_before_landing_and_zero_after_the_window(self):
        landing = np.array([0.5, 0.8])
        np.testing.assert_allclose(_intro_particle_fade(0.4, landing), [1.0, 1.0])
        np.testing.assert_allclose(
            _intro_particle_fade(0.5 + INTRO_REVEAL_WIDTH, landing),
            [0.0, 1.0],
            atol=1e-12,
        )
        samples = [
            float(_intro_particle_fade(0.5 + INTRO_REVEAL_WIDTH * index / 20, landing)[0])
            for index in range(21)
        ]
        self.assertEqual(samples, sorted(samples, reverse=True))
        self.assertAlmostEqual(samples[10], 0.5, places=9)

    def test_settle_rises_to_one_at_landing(self):
        landing = np.array([0.6])
        self.assertEqual(float(_intro_landing_settle(0.3, landing)[0]), 0.0)
        self.assertEqual(
            float(_intro_landing_settle(0.6 - INTRO_SETTLE_SPAN, landing)[0]), 0.0
        )
        self.assertEqual(float(_intro_landing_settle(0.6, landing)[0]), 1.0)
        self.assertEqual(float(_intro_landing_settle(0.9, landing)[0]), 1.0)
        samples = [
            float(
                _intro_landing_settle(
                    0.6 - INTRO_SETTLE_SPAN * (10 - index) / 10, landing
                )[0]
            )
            for index in range(11)
        ]
        self.assertEqual(samples, sorted(samples))

    def test_equivalent_opacity_accumulates_along_the_view_ray(self):
        alpha = np.array([0.0, 0.25, 1.0])
        np.testing.assert_allclose(_intro_equivalent_opacity(alpha, 1.0, 1.0), alpha)
        np.testing.assert_allclose(
            _intro_equivalent_opacity(alpha, 2.0, 1.0), [0.0, 0.4375, 1.0]
        )
        # 读不到单位距离时退回基线本身。
        np.testing.assert_allclose(_intro_equivalent_opacity(alpha, 2.0, 0.0), alpha)
        np.testing.assert_allclose(_intro_equivalent_opacity(alpha, 2.0, float("nan")), alpha)


class ReplacementTests(IntroSessionTestCase):
    """入场中触发替换：体素恢复、观察者与定时器清理，旧实例恰好释放一次。"""

    entry = _with_release_log(entry_source())

    def test_replacement_during_intro_restores_the_volume(self):
        self.assertTrue(self.begin())
        self.tick(0.5)
        old = self.plugin
        new = type(old)()
        self.assertTrue(self.session.intro_active)
        self.assertIsNotNone(self.volume_session._reveal)

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertIs(self.manager.record(PLUGIN_ID).instance, new)
        self.assertIsNone(self.session._intro)
        self.assertFalse(self.session.intro_active)
        self.assertIsNone(self.volume_session._reveal)
        self.assert_single_component()
        self.assertEqual(self.window.plotter.iren.observers, {})
        timer = self.session._intro_timer
        self.assertTrue(timer is None or not timer.isActive())
        self.assertTrue(self.volume_session.volume.GetVisibility())
        self.assertEqual(old.finished, [False])
        self.assertEqual(new.finished, [])
        self.assertEqual(type(old).RELEASES, [old])

        # 新实例可以重新播一次入场。
        self.assertTrue(self.begin())
        self.assertIs(self.session._intro.instance, new)

    def test_replacement_stops_a_running_intro_timer(self):
        self.assertTrue(self.session.begin_volume_intro())
        timer = self.session._intro_timer
        self.assertTrue(timer.isActive())
        old = self.plugin
        new = type(old)()

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertFalse(timer.isActive())
        self.assertIsNone(self.session._intro)
        self.assertIsNone(self.volume_session._reveal)
        self.assertEqual(self.window.plotter.iren.observers, {})
        self.assertEqual(old.finished, [False])
        self.assertEqual(type(old).RELEASES, [old])



if __name__ == "__main__":
    unittest.main()
