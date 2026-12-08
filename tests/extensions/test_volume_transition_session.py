# -*- coding: utf-8 -*-
"""宿主过渡控制器（API 5）：退场与吸回的开始、帧循环、带掩码揭示、取消与收尾。

插件走真实的安装与加载事务（合成包 + `install_package` + `PluginManager`），
体渲染会话是真实的 `VolumeRenderSession`（离屏，只建场景、不绘制像素），叠加层与
时钟用 `tests.support.volume_intro` 里的替身：缺失体素掩码、抽样、协议校验、到达场、
带掩码的逐体素揭示与收尾都走生产实现，只有 OpenGL 绘制被替换。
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

from bandscope.core.crop_model import CropSelection, apply_selection
from bandscope.extensions.plugin_host import (
    INTRO_LANDING_GAIN_MAX,
    INTRO_OVERLAY_EPSILON,
    INTRO_SAMPLE_SEED,
    MAX_INTRO_DURATION,
    MAX_INTRO_POINTS,
    MIN_INTRO_DURATION,
    MIN_INTRO_POINTS,
    PluginSession,
)
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    intro_world_positions,
    reindex_display_arrays,
    sample_intro_targets,
    shifted_origin,
    vtk_flat_indices,
)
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
    RecordingReveal,
    make_volume_session,
    make_window,
    synthetic_volume,
)

# 宿主画第一帧时才导入渲染模块；提前导入，避免在假时钟下发生重量级导入。
from bandscope.rendering import volume_intro as _rendering_intro  # noqa: F401
from bandscope.rendering.volume_intro import intro_rgba

PLUGIN_ID = "transition_probe"
REQUIRES_APP = ">=1.25.0,<2.0.0"
CAPABILITIES = ["volume_intro_overlay", "volume_transition_overlay"]

#: 退场帧的逐点不透明度：前半段可见、后半段不可见。
_EXIT_ALPHA = "np.linspace(1.0, 0.0, source.point_count).astype(np.float32)"

_ENTRY_TEMPLATE = """
import numpy as np

from bandscope.extensions.api import Plugin, VolumeIntroPoints


class Plugin(Plugin):
    def __init__(self):
        self.started = []
        self.progress = []
        self.finished = []
        self.kinds = []

    def create_panel(self, host):
        return None

    def volume_intro_point_count(self):
        return 300

    def volume_intro_duration(self):
        return 2.0

    def volume_intro_frame(self, source, progress):
        return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            landing=np.linspace(0.55, 0.89, source.point_count).astype(np.float32),
            opacity=0.9,
        )

    def volume_transition_point_count(self, kind):
        self.kinds.append(str(kind))
        return {points}

    def volume_transition_duration(self, kind):
        return {duration}

    def on_volume_transition_started(self, source):
        self.started.append(source)

    def volume_transition_frame(self, source, progress):
        self.progress.append(float(progress))
        {frame}

    def on_volume_transition_finished(self, source, *, completed):
        self.finished.append(bool(completed))
"""

_FRAME_COOPERATIVE = """return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            landing=np.linspace(0.55, 0.89, source.point_count).astype(np.float32),
            scalars=np.asarray(source.weights, dtype=np.float32),
            opacity=0.9,
            size=1.0,
            shape="cube",
            alpha={alpha},
        )"""

_FRAME_NONE_LATE = """if progress >= 0.5:
            return None
        return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            landing=np.linspace(0.55, 0.89, source.point_count).astype(np.float32),
            opacity=0.9,
        )"""

_FRAME_RAISES_LATE = """if progress >= 0.5:
            raise RuntimeError("boom")
        return VolumeIntroPoints(
            positions=np.asarray(source.targets, dtype=np.float32),
            landing=np.linspace(0.55, 0.89, source.point_count).astype(np.float32),
            opacity=0.9,
        )"""

_FRAME_INVALID_LATE = """positions = np.array(source.targets, dtype=np.float32, copy=True)
        if progress >= 0.5:
            positions[0, 0] = np.nan
        return VolumeIntroPoints(
            positions=positions,
            landing=np.linspace(0.55, 0.89, source.point_count).astype(np.float32),
            opacity=0.9,
        )"""


def entry_source(*, points=300, duration=2.0, frame=None, alpha="None"):
    """按声明的点数、时长与帧行为生成一份入口源码。"""
    body = (frame or _FRAME_COOPERATIVE).format(alpha=alpha)
    return _ENTRY_TEMPLATE.format(points=points, duration=duration, frame=body)


class _SlowOverlay(FakeOverlay):
    """每帧绘制都要花时间：用推进假时钟代替真的等待。"""

    def __init__(self, clock, cost):
        super().__init__()
        self._clock = clock
        self._cost = float(cost)

    def show(self, positions, rgba, **kwargs):
        super().show(positions, rgba, **kwargs)
        self._clock.advance(self._cost)


class TransitionSessionTestCase(unittest.TestCase):
    """装一个合成过渡插件，并用真实的体渲染会话搭出宿主会话。"""

    #: 子类可覆盖：入口源码（默认是协作式插件）。
    entry = None
    #: 子类可覆盖：清单里声明的能力。
    capabilities = CAPABILITIES
    #: 子类可覆盖：体数据形状。
    volume_shape = (16, 16, 20)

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
        self.assertIsNotNone(record, "合成过渡插件没有装上")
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

        # 两个真实的裁剪上下文：整页与它的裁剪页（与 on_cut / 切回来源页落下的载荷同构）。
        coords = {
            key: np.arange(size, dtype=float)
            for key, size in zip(("X", "Y", "E"), self.volume_shape)
        }
        self.full_context = {
            "view": "3d",
            "data": self.data,
            "coords": coords,
            "full_shape": self.volume_shape,
        }
        self.cropped_context = apply_selection(
            self.full_context, CropSelection("3d", ("X", "Y", "E"), (4, 11, 4, 11, 5, 14))
        )
        self.window.current_render_context = self.full_context

        RecordingReveal.log = None
        RecordingReveal.created = []
        self.addCleanup(setattr, RecordingReveal, "log", None)
        self.addCleanup(setattr, RecordingReveal, "created", [])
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

    def _install(self, source, root=None):
        """装一个合成插件；同一用例里装第二个变体时换一个根目录。"""
        root = Path(root) if root is not None else self.root
        manifest = manifest_payload(
            PLUGIN_ID,
            api_version=5,
            requires_app=REQUIRES_APP,
            entry_point="entry:Plugin",
            capabilities=list(self.capabilities),
        )
        archive = make_plugin_archive(
            root / "dist" / (PLUGIN_ID + ".bsplugin"),
            manifest=manifest,
            entry_source=source,
        )
        install_synthetic(archive, root=root, app_version=INTRO_HOST_VERSION)
        manager = PluginManager(app_version=INTRO_HOST_VERSION, root=root)
        manager.startup()
        return manager

    def _close_session(self):
        if not self._closed:
            self._closed = True
            self.session.shutdown()

    # -- 驱动 -----------------------------------------------------------
    def set_current(self, context):
        """把当前渲染上下文与体渲染会话都换成 `context`（新页首帧渲染之后的样子）。"""
        self.window.current_render_context = context
        self.volume_session.render(
            context["data"],
            LEVELS,
            "linear",
            show_axes=False,
            render=False,
            data_bounds=context.get("data_bounds"),
            full_shape=context.get("full_shape"),
        )

    def begin(self, kind, other, current):
        """启动过渡并停掉定时器：之后的帧由测试手动推进。"""
        self.set_current(current)
        started = self.session.begin_volume_transition(kind, other)
        timer = self.session._transition_timer
        if timer is not None:
            timer.stop()
        return started

    def begin_exit(self):
        """退场：当前渲染的是裁剪页，另一侧是来源页。"""
        return self.begin("exit", self.full_context, self.cropped_context)

    def begin_enter(self):
        """吸回：当前渲染的是来源页，另一侧是刚离开的裁剪页。"""
        return self.begin("enter", self.cropped_context, self.full_context)

    def tick(self, seconds=0.0):
        if seconds:
            self.clock.advance(seconds)
        self.session._tick_volume_transition()

    def advance_to(self, progress):
        """把时钟拨到指定进度并跑一帧；进度 1 多给一点余量，保证这一帧收尾。"""
        run = self.session._transition
        self.assertIsNotNone(run, "过渡没有在播放")
        elapsed = self.clock.now - run.started_at
        target = run.duration * float(progress)
        self.tick(max(0.0, target - elapsed) + (1e-6 if progress >= 1.0 else 0.0))

    def interact(self):
        """在三维视图里触发一次交互：等价于用户开始拖动视角。"""
        observers = self.window.plotter.iren.observers
        callbacks = [callback for event, callback in observers.values() if event == "StartInteractionEvent"]
        self.assertTrue(callbacks, "过渡没有装交互观察者")
        for callback in callbacks:
            callback()

    # -- 接线断言 -------------------------------------------------------
    def scalars(self):
        return self.volume_session.volume.mapper.GetInput().GetPointData().GetScalars()

    def assert_revealing(self):
        self.assertEqual(self.scalars().GetNumberOfComponents(), 2)
        prop = self.volume_session.volume.GetProperty()
        self.assertEqual(prop.GetIndependentComponents(), 0)
        self.assertIsNotNone(self.volume_session._reveal)

    def assert_single_component(self):
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        prop = self.volume_session.volume.GetProperty()
        self.assertEqual(prop.GetIndependentComponents(), 1)
        self.assertGreater(prop.GetScalarOpacity().GetSize(), 2)
        self.assertIsNone(self.volume_session._reveal)

    def removed_mask(self):
        """整页网格上被裁剪页去掉的体素（C 序布尔掩码）。"""
        from bandscope.core.crop_model import missing_samples_mask

        return missing_samples_mask(self.full_context, self.cropped_context)


class BeginTests(TransitionSessionTestCase):
    def test_exit_plays_without_a_reveal_channel(self):
        self.assertTrue(self.begin_exit())
        run = self.session._transition
        self.assertIsNotNone(run)
        self.assertTrue(self.session.transition_active)
        self.assertIsNone(run.reveal)
        self.assertIsNone(self.volume_session._reveal)
        self.assert_single_component()
        self.assertEqual(self.plugin.kinds, ["exit"])
        self.assertEqual(len(self.plugin.started), 1)
        source = self.plugin.started[0]
        self.assertEqual(source.kind, "exit")
        # 目标体素数等于插件声明的点数；来源页的网格就是被去掉体素所在的网格。
        self.assertEqual(source.point_count, 300)
        self.assertEqual(tuple(source.shape), self.volume_shape)
        self.assertEqual(len(self.overlay.frames), 1)

    def test_exit_targets_are_the_removed_voxels_in_the_source_grid(self):
        self.assertTrue(self.begin_exit())
        source = self.plugin.started[0]
        mask = self.removed_mask()
        origin_new, spacing = self.volume_session.world_frame()
        expected_origin = shifted_origin(origin_new, (4, 4, 5), spacing)
        self.assertEqual(tuple(round(value, 6) for value in source.origin),
                         tuple(round(value, 6) for value in expected_origin))
        flat, weights = sample_intro_targets(
            self.data,
            self.volume_session.level_info,
            count=300,
            seed=INTRO_SAMPLE_SEED + 1,
            restrict=mask,
        )
        np.testing.assert_array_equal(np.asarray(source.weights), weights)
        np.testing.assert_allclose(
            np.asarray(source.targets),
            intro_world_positions(flat, self.volume_shape, origin=expected_origin, spacing=spacing),
            rtol=1e-6,
            atol=1e-6,
        )
        self.assertTrue(np.all(mask.reshape(-1)[flat]))

    def test_enter_attaches_a_masked_reveal(self):
        self.assertTrue(self.begin_enter())
        run = self.session._transition
        self.assertIsNotNone(run.reveal)
        self.assertIs(self.volume_session._reveal, run.reveal)
        self.assert_revealing()
        source = self.plugin.started[0]
        self.assertEqual(source.kind, "enter")
        self.assertEqual(tuple(source.shape), self.volume_shape)
        # 隐藏子集正好是被裁剪页去掉的体素（VTK 点序）。
        mask = self.removed_mask()
        hidden = np.flatnonzero(np.asarray(run.hidden))
        self.assertTrue(np.array_equal(hidden, np.flatnonzero(mask.ravel(order="F"))))
        # 第 0 帧：隐藏子集为 0，其余体素保持基线。
        alpha = run.reveal.alpha()
        np.testing.assert_allclose(alpha[hidden], 0.0, rtol=0, atol=0)
        keep = np.ones(alpha.size, dtype=bool)
        keep[hidden] = False
        np.testing.assert_allclose(alpha[keep], run.reveal.record["baseline"][keep], rtol=1e-6, atol=1e-6)

    def test_enter_arrival_field_covers_the_hidden_subset(self):
        self.assertTrue(self.begin_enter())
        run = self.session._transition
        record = run.reveal.record
        hidden = set(np.flatnonzero(np.asarray(run.hidden)).tolist())
        self.assertEqual(set(np.asarray(record["order"]).tolist()), hidden)
        self.assertTrue(np.all(np.diff(np.asarray(record["arrival"])) >= 0))
        self.assertTrue(np.all(np.asarray(record["arrival"]) <= 1.0 - 0.06 + 1e-6))
        # 目标体素在 VTK 点序下的下标与宿主抽样一致。
        self.assertEqual(run.target_voxel_index.size, run.source.point_count)

    def test_can_play_reports_the_ready_plugin_and_its_directions(self):
        self.assertTrue(self.session.can_play_volume_transition())
        self.assertTrue(self.session.can_play_volume_transition("exit"))
        self.assertTrue(self.session.can_play_volume_transition("enter"))
        # 方向是否参与由插件自己声明：合成插件对任何方向都报同样的点数。
        self.assertEqual(self.plugin.kinds[-2:], ["exit", "enter"])

    def test_unknown_kind_is_refused(self):
        self.assertFalse(self.begin("sideways", self.full_context, self.cropped_context))
        self.assertIsNone(self.session._transition)

    def test_mask_that_cannot_be_computed_does_not_play(self):
        other = dict(self.full_context, full_shape=(8, 16, 20), data=self.data[:8])
        self.assertFalse(self.begin("exit", other, self.cropped_context))
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.plugin.started, [])

    def test_nothing_removed_does_not_play(self):
        self.assertFalse(self.begin("exit", self.full_context, self.full_context))
        self.assertIsNone(self.session._transition)

    def test_degenerate_declarations_do_not_play(self):
        for index, source in enumerate((entry_source(points=0), entry_source(duration=0.0))):
            with self.subTest(source=source[:0]):
                manager = self._install(source, root=self.root / f"alt{index}")
                self.addCleanup(manager.shutdown)
                session = PluginSession(self.window, manager=manager, intro_overlay=self.overlay)
                self.addCleanup(session.shutdown)
                self.set_current(self.cropped_context)
                self.assertFalse(session.begin_volume_transition("exit", self.full_context))
                self.assertIsNone(session._transition)

    def test_counts_and_durations_are_clamped(self):
        mask = self.removed_mask()
        for index, (points, duration, expected_duration) in enumerate((
            (10, 0.01, MIN_INTRO_DURATION),
            (10 ** 7, 10 ** 4, MAX_INTRO_DURATION),
        )):
            with self.subTest(points=points):
                manager = self._install(
                    entry_source(points=points, duration=duration),
                    root=self.root / f"alt{index}",
                )
                self.addCleanup(manager.shutdown)
                session = PluginSession(self.window, manager=manager, intro_overlay=self.overlay)
                self.addCleanup(session.shutdown)
                self.set_current(self.cropped_context)
                pool = sample_intro_targets(
                    self.data,
                    self.volume_session.level_info,
                    count=MAX_INTRO_POINTS,
                    seed=INTRO_SAMPLE_SEED + 1,
                    restrict=mask,
                )[0].size
                self.assertTrue(session.begin_volume_transition("exit", self.full_context))
                run = session._transition
                self.assertEqual(run.duration, expected_duration)
                # 声明的点数先按宿主区间裁剪，再被候选池截断。
                self.assertEqual(
                    run.source.point_count,
                    min(max(points, MIN_INTRO_POINTS), MAX_INTRO_POINTS, pool),
                )
                session.cancel_volume_transition()


class GlideSessionTests(TransitionSessionTestCase):
    """带上一页显示数组快照的过渡：映射滑移、退场揭示通道与粒子校准。"""

    def setUp(self):
        super().setUp()
        # 亮区放在裁剪范围之外：整页与裁剪页的归一化范围不同，滑移才有东西可做。
        self.data = self.data.copy()
        self.data[0:2, :, :] = 2.0
        self.full_context = dict(self.full_context, data=self.data)
        self.cropped_context = apply_selection(
            self.full_context, CropSelection("3d", ("X", "Y", "E"), (4, 11, 4, 11, 5, 14))
        )
        self.window.current_render_context = self.full_context

    def snapshot(self, context, page_id):
        """让会话渲染 context 并导出它的显示数组快照（与主窗口捕获点同一套）。"""
        self.volume_session.render(
            context["data"], LEVELS, "linear", show_axes=False, render=False,
            data_bounds=context.get("data_bounds"), full_shape=context.get("full_shape"),
        )
        domain = self.volume_session.domain()
        return {
            "display": self.volume_session.export_display_arrays(),
            "shape": tuple(self.volume_session.shape),
            "full_shape": tuple(domain[0]),
            "data_bounds": tuple(domain[1]),
            "level_info": dict(self.volume_session.level_info),
            "cmap": "magma",
            "page_id": page_id,
        }

    def begin_with(self, kind, other, current, snapshot, other_page_id):
        self.set_current(current)
        started = self.session.begin_volume_transition(
            kind, dict(other, page_id=other_page_id), outgoing=snapshot
        )
        timer = self.session._transition_timer
        if timer is not None:
            timer.stop()
        return started

    def buffer(self, run):
        return np.array(run.reveal._channel.buffer, dtype=np.float32, copy=True)

    def test_exit_with_a_snapshot_attaches_a_glide_reveal(self):
        snapshot = self.snapshot(self.full_context, "source")
        self.assertTrue(self.begin_with(
            "exit", self.full_context, self.cropped_context, snapshot, "source"
        ))
        run = self.session._transition
        self.assertIsNotNone(run.reveal)
        self.assertTrue(run.morph_active)
        self.assert_revealing()
        self.assertTrue(self.session.transition_reveal_stats()["morph_active"])
        # 第 0 帧：缓冲等于上一页显示数组重索引到子页网格；被去掉的体素为 0。
        hidden = np.flatnonzero(np.asarray(run.hidden))
        expected = reindex_display_arrays(
            snapshot["display"], snapshot["shape"], snapshot["data_bounds"],
            self.cropped_context["data"].shape, self.cropped_context["data_bounds"],
        )
        buffer = self.buffer(run)
        np.testing.assert_array_equal(buffer[hidden], 0.0)
        keep = np.ones(buffer.shape[0], dtype=bool)
        keep[hidden] = False
        np.testing.assert_allclose(buffer[keep], expected[keep], rtol=1e-6, atol=1e-6)

    def test_exit_particles_start_with_the_outgoing_appearance(self):
        snapshot = self.snapshot(self.full_context, "source")
        self.assertTrue(self.begin_with(
            "exit", self.full_context, self.cropped_context, snapshot, "source"
        ))
        run = self.session._transition
        self.assertIsNotNone(run.particle_out)
        self.assertEqual(run.particle_out.shape[0], run.source.point_count)
        # 第 0 帧的粒子颜色来自上一页的颜色坐标，而不是新页的显示位置。
        expected = intro_rgba(
            run.particle_out[:, 0], "magma", self.volume_session.level_info
        )
        alpha = np.float32(0.9) * run.exit_alpha0
        alive = alpha > INTRO_OVERLAY_EPSILON
        np.testing.assert_allclose(
            self.overlay.last_rgba[:, :3], expected[alive][:, :3], rtol=1e-5, atol=1e-5
        )
        np.testing.assert_allclose(self.overlay.last_rgba[:, 3], alpha[alive], rtol=1e-5, atol=1e-5)
        self.assertTrue(np.all(run.exit_alpha0 >= 0.0) and np.all(run.exit_alpha0 <= 1.0))
        self.assertLessEqual(run.exit_gain, INTRO_LANDING_GAIN_MAX)

    def test_enter_glides_from_the_child_page_and_keeps_hidden_voxels_dark(self):
        snapshot = self.snapshot(self.cropped_context, "cut")
        self.set_current(self.full_context)
        incoming = self.volume_session.export_display_arrays()
        started = self.session.begin_volume_transition(
            "enter", dict(self.cropped_context, page_id="cut"), outgoing=snapshot
        )
        timer = self.session._transition_timer
        if timer is not None:
            timer.stop()
        self.assertTrue(started)
        run = self.session._transition
        self.assertTrue(run.morph_active)
        hidden = np.flatnonzero(np.asarray(run.hidden))
        expected = reindex_display_arrays(
            snapshot["display"], snapshot["shape"], snapshot["data_bounds"],
            self.full_context["data"].shape, self.volume_session.domain()[1],
        )
        buffer = self.buffer(run)
        np.testing.assert_array_equal(buffer[hidden], 0.0)
        keep = np.ones(buffer.shape[0], dtype=bool)
        keep[hidden] = False
        np.testing.assert_allclose(buffer[keep], expected[keep], rtol=1e-6, atol=1e-6)
        # 中段：尚未到达的隐藏体素仍然严格为 0。
        self.advance_to(0.6)
        order = np.asarray(run.reveal._order)
        arrival = np.asarray(run.reveal._arrival)
        alpha = run.reveal.alpha()
        pending = order[arrival > 0.6]
        self.assertGreater(pending.size, 0)
        np.testing.assert_array_equal(alpha[pending], 0.0)
        # 末帧：两个分量都回到新页的显示数组。
        run.reveal.advance(1.0)
        np.testing.assert_allclose(self.buffer(run), incoming, rtol=1e-6, atol=1e-6)
        self.session.cancel_volume_transition()

    def test_slow_frames_switch_the_glide_to_every_other_frame(self):
        snapshot = self.snapshot(self.full_context, "source")
        self.overlay = _SlowOverlay(self.clock, 0.2)
        self.session = PluginSession(
            self.window, manager=self.manager, intro_overlay=self.overlay
        )
        self.addCleanup(self.session.shutdown)
        self.assertTrue(self.begin_with(
            "exit", self.full_context, self.cropped_context, snapshot, "source"
        ))
        run = self.session._transition
        self.assertTrue(run.morph_active)
        for _ in range(6):
            if self.session._transition is not run:
                break
            self.tick(0.01)
        self.assertEqual(run.morph_stride, 2)
        self.assertEqual(self.session.transition_reveal_stats()["morph_stride"], 2)

    def test_identical_mappings_keep_the_plain_exit_path(self):
        # 两页的归一化范围完全相同：滑移不启用，退场照旧不挂揭示通道。
        data = np.full(self.volume_shape, 0.25, dtype=np.float32)
        data[8, 8, :] = 1.0
        full = dict(self.full_context, data=data)
        cropped = apply_selection(full, CropSelection("3d", ("X", "Y", "E"), (4, 11, 4, 11, 5, 14)))
        snapshot = self.snapshot(full, "source")
        self.assertTrue(self.begin_with("exit", full, cropped, snapshot, "source"))
        run = self.session._transition
        self.assertIsNone(run.reveal)
        self.assertFalse(run.morph_active)
        self.assert_single_component()

    def test_snapshot_from_another_page_is_ignored(self):
        snapshot = self.snapshot(self.full_context, "elsewhere")
        self.assertTrue(self.begin_with(
            "exit", self.full_context, self.cropped_context, snapshot, "source"
        ))
        run = self.session._transition
        self.assertIsNone(run.reveal)
        self.assertFalse(run.morph_active)

    def test_snapshot_with_a_mismatched_grid_is_ignored(self):
        snapshot = self.snapshot(self.full_context, "source")
        broken = dict(snapshot, shape=(4, 4, 4), data_bounds=(0, 3, 0, 3, 0, 3))
        self.assertTrue(self.begin_with(
            "exit", self.full_context, self.cropped_context, broken, "source"
        ))
        self.assertFalse(self.session._transition.morph_active)


class NoCapabilityTests(TransitionSessionTestCase):
    capabilities = ["volume_intro_overlay"]

    def test_plugin_without_the_capability_does_not_play(self):
        self.assertFalse(self.begin_exit())
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.plugin.started, [])
        self.assertFalse(self.session.can_play_volume_transition())
        self.assertFalse(self.session.can_play_volume_transition("exit"))


class FrameTests(TransitionSessionTestCase):
    entry = entry_source(alpha=_EXIT_ALPHA)

    def test_exit_uses_the_per_point_alpha(self):
        self.assertTrue(self.begin_exit())
        source = self.plugin.started[0]
        expected = np.linspace(1.0, 0.0, source.point_count).astype(np.float32)
        # 逐点 alpha 来自插件：alpha 为 0 的那个粒子不画，其余按各自的不透明度画。
        self.assertEqual(self.overlay.frames[-1]["count"], source.point_count - 1)
        np.testing.assert_allclose(
            self.overlay.last_rgba[:, 3], expected[:-1], rtol=1e-6, atol=1e-6
        )
        self.assertTrue(np.all(self.overlay.last_rgba[:, 3] > INTRO_OVERLAY_EPSILON))
        self.advance_to(0.4)
        self.assertEqual(self.overlay.frames[-1]["count"], source.point_count - 1)

    def test_exit_without_alpha_uses_the_layer_opacity(self):
        self.manager = self._install(entry_source(), root=self.root / "alt")
        self.addCleanup(self.manager.shutdown)
        self.plugin = self.manager.record(PLUGIN_ID).instance
        self.session = PluginSession(self.window, manager=self.manager, intro_overlay=self.overlay)
        self.addCleanup(self.session.shutdown)
        self.assertTrue(self.begin_exit())
        self.advance_to(0.5)
        np.testing.assert_allclose(self.overlay.last_rgba[:, 3], 0.9, rtol=1e-5, atol=1e-5)

    def test_enter_lights_only_the_hidden_subset(self):
        self.assertTrue(self.begin_enter())
        run = self.session._transition
        hidden = np.flatnonzero(np.asarray(run.hidden))
        keep = np.ones(run.reveal.record["baseline"].size, dtype=bool)
        keep[hidden] = False
        self.advance_to(0.7)
        alpha = run.reveal.alpha()
        np.testing.assert_allclose(alpha[keep], run.reveal.record["baseline"][keep], rtol=1e-6, atol=1e-6)
        self.assertTrue(np.any(alpha[hidden] > 0.0))
        self.assertTrue(np.any(alpha[hidden] < run.reveal.record["baseline"][hidden]))
        self.advance_to(1.0)
        self.assertIsNone(self.session._transition)
        self.assert_single_component()

    def test_progress_one_finishes_and_notifies(self):
        self.assertTrue(self.begin_exit())
        self.advance_to(1.0)
        self.assertIsNone(self.session._transition)
        self.assertFalse(self.session.transition_active)
        self.assertEqual(self.plugin.finished, [True])
        self.assertGreaterEqual(self.overlay.cleared, 1)
        self.assertFalse(self.overlay.active)

    def test_interaction_cancels_immediately(self):
        self.assertTrue(self.begin_enter())
        self.interact()
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()
        self.assertFalse(self.overlay.active)

    def test_leaving_the_3d_view_cancels(self):
        from types import SimpleNamespace

        self.assertTrue(self.begin_enter())
        self.session.notify_context(SimpleNamespace(view="2d"))
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()

    def test_scene_change_cancels_on_the_next_frame(self):
        self.assertTrue(self.begin_enter())
        # 换一份数据：场景指纹变了，下一帧必须收尾，而不是继续对着旧目标画。
        self.volume_session.render(
            synthetic_volume(self.volume_shape), LEVELS, "linear", show_axes=False, render=False
        )
        self.tick()
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.plugin.finished, [False])

    def test_a_new_transition_replaces_the_previous_one(self):
        self.assertTrue(self.begin_exit())
        self.assertTrue(self.begin_enter())
        self.assertEqual(self.plugin.finished, [False])
        self.assertEqual(self.session._transition.kind, "enter")

    def test_starting_an_intro_cancels_the_transition(self):
        self.assertTrue(self.begin_enter())
        started = self.session.begin_volume_intro()
        timer = self.session._intro_timer
        if timer is not None:
            timer.stop()
        self.assertTrue(started)
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.plugin.finished, [False])
        self.session.cancel_volume_intro()

    def test_slow_frames_downgrade_to_point_sprites(self):
        self.overlay = _SlowOverlay(self.clock, 0.2)
        self.session = PluginSession(self.window, manager=self.manager, intro_overlay=self.overlay)
        self.addCleanup(self.session.shutdown)
        self.assertTrue(self.begin_exit())
        for _ in range(4):
            self.tick(0.01)
        self.assertTrue(self.session._transition.force_points)
        self.assertEqual(self.overlay.frames[-1]["shape"], "point")


class FailureTests(TransitionSessionTestCase):
    def _run_late_failure(self, source):
        self.manager = self._install(source, root=self.root / "alt")
        self.addCleanup(self.manager.shutdown)
        self.plugin = self.manager.record(PLUGIN_ID).instance
        self.session = PluginSession(self.window, manager=self.manager, intro_overlay=self.overlay)
        self.addCleanup(self.session.shutdown)
        self.assertTrue(self.begin_enter())
        self.advance_to(0.6)
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.plugin.finished, [False])
        self.assert_single_component()
        self.assertFalse(self.overlay.active)

    def test_frame_returning_none_finishes_cleanly(self):
        self._run_late_failure(entry_source(frame=_FRAME_NONE_LATE))

    def test_frame_raising_finishes_cleanly(self):
        self._run_late_failure(entry_source(frame=_FRAME_RAISES_LATE))

    def test_invalid_points_are_refused_and_finish_cleanly(self):
        self._run_late_failure(entry_source(frame=_FRAME_INVALID_LATE))


class StatsTests(TransitionSessionTestCase):
    def test_stats_report_the_kind_and_frames(self):
        self.assertTrue(self.begin_enter())
        stats = self.session.transition_reveal_stats()
        self.assertEqual(stats["kind"], "enter")
        self.assertTrue(stats["bound"])
        self.assertGreater(stats["visible_voxels"], 0)
        self.advance_to(0.5)
        stats = self.session.transition_reveal_stats()
        self.assertGreaterEqual(stats["frames"], 1)
        self.session.cancel_volume_transition()
        self.assertIsNone(self.session.transition_reveal_stats())


if __name__ == "__main__":
    unittest.main()
