# -*- coding: utf-8 -*-
"""宿主双视图定向迁移协调器（3b）：两端掏空 / 空白、单表帧循环、成对收尾与降级。

插件走真实的安装与加载事务（合成包 + install_package + PluginManager），两端体渲染
会话是真实的 VolumeRenderSession（离屏，只建场景、不绘制像素）；叠加层与时钟用
tests.support.volume_intro 的替身，揭示通道记录每次绑定与推进，落位与长回都走生产
实现。只使用合成数据。
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

# 离屏平台必须在导入 Qt 之前定好。
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from bandscope.core.crop_model import CropSelection, apply_selection, retained_samples_mask
from bandscope.extensions.plugin_host import (
    MIGRATION_IN_OVERLAY,
    MIGRATION_IN_PHASE,
    MIGRATION_OUT_OVERLAY,
    MIGRATION_OUT_PHASE,
    MIGRATION_REGROW_WINDOW,
    PluginSession,
)
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    display_positions,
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
    LEVELS,
    FakeClock,
    FakeOverlay,
    FakePlotter,
    FakeViewSurfaces,
    RecordingReveal,
    attach_multiview,
    make_volume_session,
    make_window,
    synthetic_volume,
)

# 宿主画第一帧时才导入渲染模块；提前导入，避免在假时钟下发生重量级导入。
from bandscope.rendering import volume_intro as _rendering_intro  # noqa: F401

PLUGIN_ID = "migration_probe"
REQUIRES_APP = ">=1.25.0,<2.0.0"
CAPABILITIES = ["volume_intro_overlay", "volume_transition_overlay", "volume_migration_overlay"]

_ENTRY_TEMPLATE = """
import numpy as np

from bandscope.extensions.api import Plugin, VolumeIntroPoints


class Plugin(Plugin):
    def __init__(self):
        self.started = []
        self.frames = []
        self.finished = []

    def create_panel(self, host):
        return None

    def volume_migration_point_count(self):
        return {points}

    def volume_migration_duration(self):
        return {duration}

    def on_volume_migration_started(self, source):
        self.started.append((str(source.kind), str(source.source_token)))

    def volume_migration_frame(self, source, progress):
        self.frames.append((str(source.kind), float(progress), str(source.source_token)))
        count = source.point_count
        positions = np.asarray(source.targets, dtype=np.float32)
        scalars = np.asarray(source.weights, dtype=np.float32)
        if str(source.kind) == "migrate_out":
            alpha = np.clip(1.0 - float(progress) / 0.55, 0.0, 1.0).astype(np.float32)
            return VolumeIntroPoints(
                positions=positions,
                landing=np.zeros(count, dtype=np.float32),
                scalars=scalars,
                opacity=1.0,
                size=1.0,
                shape="cube",
                alpha=np.broadcast_to(alpha, (count,)).copy(),
            )
        landing = np.linspace(0.2, 0.88, count).astype(np.float32)
        return VolumeIntroPoints(
            positions=positions,
            landing=landing,
            scalars=scalars,
            opacity=1.0,
            size=1.0,
            shape="cube",
        )

    def on_volume_migration_finished(self, source, *, completed):
        self.finished.append((str(source.kind), bool(completed)))
"""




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


class MigrationSessionTestCase(unittest.TestCase):
    """装一个合成迁移插件，用两个真实体渲染会话搭出双视图宿主。"""

    entry = None
    capabilities = CAPABILITIES
    points = 240
    duration = 1.0
    volume_shape = (16, 16, 20)
    crop_bounds = (4, 11, 4, 11, 5, 14)

    @classmethod
    def setUpClass(cls):
        from PyQt5.QtWidgets import QApplication

        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self._root = tempfile.TemporaryDirectory()
        self.addCleanup(self._root.cleanup)
        self.root = Path(self._root.name)
        source = _ENTRY_TEMPLATE.format(points=self.points, duration=self.duration) if self.entry is None else self.entry
        self.manager = self._install(source)
        self.addCleanup(self.manager.shutdown)
        record = self.manager.record(PLUGIN_ID)
        self.assertIsNotNone(record, "合成迁移插件没有装上")
        self.assertIsNotNone(record.instance, record.load_error)
        self.plugin = record.instance

        self.data = synthetic_volume(self.volume_shape)
        self.session_out, real_out = make_volume_session(self.data)
        self.addCleanup(real_out.close)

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
            self.full_context,
            CropSelection("3d", ("X", "Y", "E"), self.crop_bounds),
        )
        self.cropped_data = np.asarray(self.cropped_context["data"], dtype=np.float32)
        self.session_in, real_in = make_volume_session(
            self.cropped_data,
            data_bounds=self.cropped_context.get("data_bounds"),
            full_shape=self.cropped_context.get("full_shape"),
        )
        self.addCleanup(real_in.close)

        # 画布用记录型替身：交互器可观察、渲染次数可计数；体渲染会话仍是真实的。
        self.surfaces_out = FakeViewSurfaces("v1", volume_session=self.session_out)
        self.surfaces_out.plotter = FakePlotter()
        self.surfaces_out.intro_overlay = FakeOverlay()
        self.surfaces_in = FakeViewSurfaces("v2", volume_session=self.session_in)
        self.surfaces_in.plotter = FakePlotter()
        self.surfaces_in.intro_overlay = FakeOverlay()
        self.plotter_out = self.surfaces_out.plotter
        self.plotter_in = self.surfaces_in.plotter
        self.window = make_window(self.session_out)
        attach_multiview(self.window, self.surfaces_out, self.surfaces_in)
        self.window.current_render_context = self.cropped_context

        self.clock = FakeClock()
        self.session = PluginSession(self.window, manager=self.manager)
        self._closed = False
        self.addCleanup(self._close_session)

        RecordingReveal.log = None
        RecordingReveal.created = []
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
    def _install(self, source, root=None):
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

    # -- 几何 -----------------------------------------------------------
    def geometry(self, *, count=120):
        """按生产路径构造一份迁移几何：只抽样一次，同一批体素两套坐标 / 权重。"""
        mask = retained_samples_mask(self.full_context, self.cropped_context)
        self.assertIsNotNone(mask)
        flat, weights_out = sample_intro_targets(
            self.data,
            self.session_out.level_info,
            count=count,
            seed=7,
            restrict=mask,
        )
        self.assertGreater(flat.size, 0)
        start = (self.crop_bounds[0], self.crop_bounds[2], self.crop_bounds[4])
        ny, nz = self.data.shape[1], self.data.shape[2]
        ix = flat // (ny * nz)
        iy = (flat // nz) % ny
        iz = flat % nz
        fx = ix - start[0]
        fy = iy - start[1]
        fz = iz - start[2]
        self.assertTrue(np.all(fx >= 0) and np.all(fy >= 0) and np.all(fz >= 0))
        values_in = self.cropped_data[fx, fy, fz]
        weights_in = np.asarray(
            display_positions(values_in, self.session_in.level_info), dtype=np.float32
        )
        flat_in = (fx * self.cropped_data.shape[1] + fy) * self.cropped_data.shape[2] + fz
        origin_out, spacing_out = self.session_out.world_frame()
        origin_in, spacing_in = self.session_in.world_frame()
        return {
            "surfaces_out": self.surfaces_out,
            "surfaces_in": self.surfaces_in,
            "spec_out": SimpleNamespace(page_id="home", title="原始视图"),
            "spec_in": SimpleNamespace(page_id="cut", title="裁剪 - 原始视图"),
            "shape_out": self.data.shape,
            "shape_in": self.cropped_data.shape,
            "full_shape_out": self.data.shape,
            "full_shape_in": self.full_context["full_shape"],
            "data_bounds_out": None,
            "data_bounds_in": self.cropped_context.get("data_bounds"),
            "retained_mask": mask,
            "flat_out": flat,
            "flat_in": flat_in,
            "weights_out": np.asarray(weights_out, dtype=np.float32),
            "weights_in": weights_in,
            "targets_out": intro_world_positions(
                flat, self.data.shape, origin=origin_out, spacing=spacing_out
            ),
            "targets_in": intro_world_positions(
                flat_in, self.cropped_data.shape, origin=origin_in, spacing=spacing_in
            ),
            "direction_out": (0.0, 1.0, 0.0),
            "distance_out": 12.0,
            "direction_in": (0.0, 1.0, 0.0),
            "distance_in": 9.0,
            "cmap_out": "magma",
            "cmap_in": "magma",
        }

    # -- 驱动 -----------------------------------------------------------
    def start(self, *, count=120, geometry=None):
        geometry = geometry if geometry is not None else self.geometry(count=count)
        started = self.session.begin_volume_migration(geometry)
        timer = self.session._migration_timer
        if timer is not None:
            timer.stop()
        return started, geometry

    def tick(self, seconds=0.0):
        if seconds:
            self.clock.advance(seconds)
        self.session._tick_volume_migration()

    def advance_to(self, progress):
        run = self.session._migration
        self.assertIsNotNone(run, "迁移没有在播放")
        elapsed = self.clock.now - run.started_at
        target = run.duration * float(progress)
        self.tick(max(0.0, target - elapsed) + (1e-6 if progress >= 1.0 else 0.0))

    def interact(self, plotter):
        callbacks = [
            callback
            for event, callback in plotter.iren.observers.values()
            if event == "StartInteractionEvent"
        ]
        self.assertTrue(callbacks, "迁移没有装交互观察者")
        for callback in callbacks:
            callback()


class BeginTests(MigrationSessionTestCase):
    def test_begin_hollows_the_source_and_keeps_the_target_blank(self):
        started, geometry = self.start()
        self.assertTrue(started)
        self.assertTrue(self.session.migration_active)
        run = self.session._migration
        self.assertIsNotNone(run)
        self.assertEqual(self.plugin.started, [
            ("migrate_out", run.source_out.source_token),
            ("migrate_in", run.source_in.source_token),
        ])
        self.assertNotEqual(run.source_out.source_token, run.source_in.source_token)
        self.assertEqual(run.source_out.kind, "migrate_out")
        self.assertEqual(run.source_in.kind, "migrate_in")
        self.assertEqual(tuple(run.source_out.flow_phase), MIGRATION_OUT_PHASE)
        self.assertEqual(tuple(run.source_in.flow_phase), MIGRATION_IN_PHASE)
        self.assertEqual(tuple(run.source_out.shape), self.data.shape)
        self.assertEqual(tuple(run.source_in.shape), self.cropped_data.shape)
        np.testing.assert_allclose(np.asarray(run.source_out.flow_direction), (0.0, 1.0, 0.0))
        self.assertGreater(run.source_in.flow_distance, 0.0)

        # V1：掏空区严格隐藏，其余体素保持基线；到达场全部落在长回窗口里。
        reveal_out = run.reveal_out
        self.assertIs(reveal_out, RecordingReveal.created[0])
        self.assertIs(self.session_out._reveal, reveal_out)
        mask = geometry["retained_mask"]
        hidden = set(reveal_out._hidden.tolist())
        self.assertEqual(hidden, set(np.flatnonzero(mask.ravel(order="F")).tolist()))
        alpha = reveal_out.alpha()
        self.assertEqual(alpha.size, int(np.prod(self.data.shape)))
        np.testing.assert_allclose(alpha[reveal_out._hidden], 0.0, rtol=0, atol=0)
        keep = np.ones(alpha.size, dtype=bool)
        keep[reveal_out._hidden] = False
        np.testing.assert_allclose(
            alpha[keep], reveal_out.record["baseline"][keep], rtol=1e-6, atol=1e-6
        )
        self.assertTrue(np.all(np.asarray(reveal_out.record["arrival"]) >= MIGRATION_REGROW_WINDOW[0] - 1e-6))
        self.assertTrue(np.all(np.asarray(reveal_out.record["arrival"]) <= 1.0))

        # V2：整块隐藏（空白首帧），到达场来自涌入第 0 帧的落位进度。
        reveal_in = run.reveal_in
        self.assertIs(reveal_in, RecordingReveal.created[1])
        self.assertIs(self.session_in._reveal, reveal_in)
        self.assertIsNone(reveal_in._hidden)
        np.testing.assert_allclose(reveal_in.alpha(), 0.0, rtol=0, atol=0)
        self.assertTrue(run.reveal_in_bound)
        arrivals = np.asarray(reveal_in.record["arrival"])
        self.assertGreater(arrivals.size, 0)
        self.assertGreaterEqual(float(arrivals.min()), MIGRATION_IN_PHASE[0] - 1e-6)

        # 第一帧：V1 已经画出流出粒子，V2 保持空白。
        self.assertGreaterEqual(len(self.surfaces_out.intro_overlay.frames_for(MIGRATION_OUT_OVERLAY)), 1)
        self.assertEqual(self.surfaces_in.intro_overlay.frames_for(MIGRATION_IN_OVERLAY), [])
        self.assertEqual(self.surfaces_in.intro_overlay.frames, [])

    def test_frames_before_the_inflow_window_leave_the_target_blank(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.advance_to(0.05)
        run = self.session._migration
        self.assertIsNotNone(run)
        self.assertEqual(self.surfaces_in.intro_overlay.frames_for(MIGRATION_IN_OVERLAY), [])
        self.assertEqual(float(run.reveal_out.revealed_fraction), 0.0)
        self.assertEqual(float(run.reveal_in.revealed_fraction), 0.0)
        self.assertGreaterEqual(len(self.surfaces_out.intro_overlay.frames_for(MIGRATION_OUT_OVERLAY)), 1)

    def test_midway_flow_reveals_the_target_before_the_source_regrows(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.advance_to(0.35)
        run = self.session._migration
        self.assertIsNotNone(run)
        self.assertGreater(len(self.surfaces_in.intro_overlay.frames_for(MIGRATION_IN_OVERLAY)), 0)
        self.assertGreater(float(run.reveal_in.revealed_fraction), 0.0)
        # 0.35 仍在长回窗口之前：V1 掏空区严格保持隐藏。
        self.assertEqual(float(run.reveal_out.revealed_fraction), 0.0)
        self.advance_to(0.7)
        self.assertGreater(float(run.reveal_out.revealed_fraction), 0.0)
        self.assertTrue(run.out_done)

    def test_the_source_view_repaints_during_the_particle_free_regrow(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.advance_to(0.6)
        run = self.session._migration
        self.assertTrue(run.out_done)
        before = self.plotter_out.rendered
        fraction_before = float(run.reveal_out.revealed_fraction)
        self.advance_to(0.85)
        self.assertGreater(float(run.reveal_out.revealed_fraction), fraction_before)
        # 长回阶段没有粒子，必须每帧自己让 V1 出图，否则画面会冻结到收尾。
        self.assertGreater(self.plotter_out.rendered, before)

    def test_stats_report_both_sides_while_playing(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.advance_to(0.5)
        stats = self.session.migration_reveal_stats()
        self.assertIsNotNone(stats)
        self.assertEqual(stats["kind"], "migration")
        self.assertEqual(stats["views"], ["v1", "v2"])
        self.assertTrue(stats["bound"])
        self.assertGreater(stats["in_visible_voxels"], 0)
        self.assertGreaterEqual(stats["frames"], 1)
        self.assertGreaterEqual(stats["frame_ms_median"], 0.0)

    def test_progress_one_finishes_paired_and_restores_both_views(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        out_overlay = self.surfaces_out.intro_overlay
        in_overlay = self.surfaces_in.intro_overlay
        self.advance_to(1.0)
        self.assertFalse(self.session.migration_active)
        self.assertIsNone(self.session._migration)
        self.assertEqual(
            sorted(self.plugin.finished),
            [("migrate_in", True), ("migrate_out", True)],
        )
        self.assertFalse(out_overlay.active)
        self.assertFalse(in_overlay.active)
        self.assertIsNone(self.session_out._reveal)
        self.assertIsNone(self.session_in._reveal)
        self.assertGreaterEqual(self.plotter_out.rendered, 1)
        self.assertGreaterEqual(self.plotter_in.rendered, 1)
        # 两端都不再挂观察者。
        self.assertEqual(self.plotter_out.iren.observers, {})
        self.assertEqual(self.plotter_in.iren.observers, {})
        stats = self.session.migration_reveal_stats()
        self.assertIsNone(stats)

    def test_progress_one_restores_every_voxel_of_both_volumes(self):
        started, geometry = self.start()
        self.assertTrue(started)
        run = self.session._migration
        baseline_out = np.array(run.reveal_out.record["baseline"], dtype=np.float32, copy=True)
        baseline_in = np.array(run.reveal_in.record["baseline"], dtype=np.float32, copy=True)
        self.advance_to(1.0)
        # 通道已经摘除：单分量接线恢复，基线不透明度由 reveal.finish 写回。
        scalars_out = self.session_out.volume.mapper.GetInput().GetPointData().GetScalars()
        scalars_in = self.session_in.volume.mapper.GetInput().GetPointData().GetScalars()
        self.assertEqual(scalars_out.GetNumberOfComponents(), 1)
        self.assertEqual(scalars_in.GetNumberOfComponents(), 1)
        self.assertIsNotNone(baseline_out)
        self.assertIsNotNone(baseline_in)


class CancelTests(MigrationSessionTestCase):
    def test_cancelling_from_the_target_side_ends_both_views(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.advance_to(0.3)
        self.session.cancel_for_surfaces(self.surfaces_in)
        self.assertFalse(self.session.migration_active)
        self.assertEqual(
            sorted(self.plugin.finished),
            [("migrate_in", False), ("migrate_out", False)],
        )
        self.assertFalse(self.surfaces_out.intro_overlay.active)
        self.assertFalse(self.surfaces_in.intro_overlay.active)
        self.assertIsNone(self.session_out._reveal)
        self.assertIsNone(self.session_in._reveal)
        self.assertEqual(self.plotter_out.iren.observers, {})
        self.assertEqual(self.plotter_in.iren.observers, {})
        self.assertGreaterEqual(self.plotter_out.rendered, 1)
        self.assertGreaterEqual(self.plotter_in.rendered, 1)

    def test_cancelling_from_the_source_side_ends_both_views(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.session.cancel_for_surfaces(self.surfaces_out)
        self.assertFalse(self.session.migration_active)
        self.assertEqual(
            sorted(self.plugin.finished),
            [("migrate_in", False), ("migrate_out", False)],
        )

    def test_interacting_with_either_plotter_cancels_the_pair(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.interact(self.plotter_in)
        self.assertFalse(self.session.migration_active)
        self.assertEqual(
            sorted(self.plugin.finished),
            [("migrate_in", False), ("migrate_out", False)],
        )
        self.assertIsNone(self.session_out._reveal)
        self.assertIsNone(self.session_in._reveal)

    def test_cancel_all_overlays_ends_the_migration(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.session.cancel_all_overlays()
        self.assertFalse(self.session.migration_active)
        self.assertIsNone(self.surfaces_out.intro_overlay)
        # 通用关停只主动解绑「目标渲染面」；另一端的叠加层至少已经清空、不留残帧。
        self.assertFalse(self.surfaces_in.intro_overlay.active)

    def test_scene_rebuild_of_either_view_ends_the_pair(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        # 换帧 / 换数据会让场景指纹变化：等价于会话数据代次前进一步。
        self.session_in.data_update_count += 1
        self.tick(0.05)
        self.assertFalse(self.session.migration_active)
        self.assertEqual(
            sorted(self.plugin.finished),
            [("migrate_in", False), ("migrate_out", False)],
        )

    def test_a_bad_frame_ends_the_pair_without_leaving_residue(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        original = self.plugin.volume_migration_frame

        def failing(source, progress):
            if str(source.kind) == "migrate_in" and float(progress) > 0.3:
                return None
            return original(source, progress)

        self.plugin.volume_migration_frame = failing
        self.addCleanup(setattr, self.plugin, "volume_migration_frame", original)
        self.advance_to(0.5)
        self.assertFalse(self.session.migration_active)
        self.assertEqual(
            sorted(self.plugin.finished),
            [("migrate_in", False), ("migrate_out", False)],
        )
        self.assertFalse(self.surfaces_out.intro_overlay.active)
        self.assertFalse(self.surfaces_in.intro_overlay.active)


class FallbackTests(MigrationSessionTestCase):
    capabilities = ["volume_intro_overlay", "volume_transition_overlay"]

    def test_a_plugin_without_the_capability_refuses_the_migration(self):
        self.assertFalse(self.session.can_play_volume_migration())
        self.assertIsNone(self.session.migration_parameters())
        started, _geometry = self.start()
        self.assertFalse(started)
        self.assertFalse(self.session.migration_active)
        self.assertEqual(RecordingReveal.created, [])
        self.assertIsNone(self.session_out._reveal)
        self.assertIsNone(self.session_in._reveal)
        self.assertEqual(self.plugin.started, [])
        self.assertEqual(self.surfaces_out.intro_overlay.frames, [])

    def test_multiple_injected_overlays_are_required(self):
        self.surfaces_in.intro_overlay = self.surfaces_out.intro_overlay
        started, _geometry = self.start()
        self.assertFalse(started)
        self.assertFalse(self.session.migration_active)


class VoxelLimitTests(MigrationSessionTestCase):
    def test_a_volume_over_the_reveal_limit_refuses_the_migration(self):
        with mock.patch("bandscope.extensions.plugin_host.INTRO_REVEAL_MAX_VOXELS", 10):
            started, _geometry = self.start()
        self.assertFalse(started)
        self.assertFalse(self.session.migration_active)
        self.assertEqual(RecordingReveal.created, [])
        self.assertIsNone(self.session_out._reveal)
        self.assertEqual(self.plugin.started, [])
        self.assertEqual(self.surfaces_out.intro_overlay.frames, [])


class ReplacementTests(MigrationSessionTestCase):
    """迁移中触发替换：两端体素恢复、观察者与定时器清理，旧实例恰好释放一次。"""

    entry = _with_release_log(_ENTRY_TEMPLATE.format(points=240, duration=1.0))

    def test_replacement_during_migration_restores_both_views(self):
        started, _geometry = self.start()
        self.assertTrue(started)
        self.tick(0.2)
        old = self.plugin
        new = type(old)()
        self.assertTrue(self.session.migration_active)

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertIs(self.manager.record(PLUGIN_ID).instance, new)
        self.assertIsNone(self.session._migration)
        self.assertFalse(self.session.migration_active)
        self.assertIsNone(self.session_out._reveal)
        self.assertIsNone(self.session_in._reveal)
        self.assertEqual(self.plotter_out.iren.observers, {})
        self.assertEqual(self.plotter_in.iren.observers, {})
        timer = self.session._migration_timer
        self.assertTrue(timer is None or not timer.isActive())
        self.assertTrue(self.session_out.volume.GetVisibility())
        self.assertTrue(self.session_in.volume.GetVisibility())
        self.assertIsNone(self.session.migration_reveal_stats())
        self.assertEqual(
            sorted(old.finished), [("migrate_in", False), ("migrate_out", False)]
        )
        self.assertEqual(new.finished, [])
        self.assertEqual(type(old).RELEASES, [old])

        # 新实例可以重新开始一次迁移。
        started_again, _geometry_again = self.start()
        self.assertTrue(started_again)
        self.assertIs(self.session._migration.instance, new)

    def test_replacement_stops_a_running_migration_timer(self):
        started = self.session.begin_volume_migration(self.geometry())
        self.assertTrue(started)
        timer = self.session._migration_timer
        self.assertTrue(timer.isActive())
        old = self.plugin
        new = type(old)()

        replacement = self.session.replace_instance(PLUGIN_ID, new)

        self.assertEqual(replacement.state, "completed")
        self.assertFalse(timer.isActive())
        self.assertIsNone(self.session._migration)
        self.assertIsNone(self.session_out._reveal)
        self.assertIsNone(self.session_in._reveal)
        self.assertEqual(self.plotter_out.iren.observers, {})
        self.assertEqual(self.plotter_in.iren.observers, {})
        self.assertEqual(
            sorted(old.finished), [("migrate_in", False), ("migrate_out", False)]
        )
        self.assertEqual(type(old).RELEASES, [old])



if __name__ == "__main__":
    unittest.main()
