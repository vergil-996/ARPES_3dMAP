# -*- coding: utf-8 -*-
"""API 5 端到端：真实构建并安装「体素蜂群入场」插件 → 裁剪退场 → 切回来源页吸回。

插件走真实的构建与安装事务（build_plugin.py + install_package），宿主会话、缺失体素
掩码、抽样、协议校验、到达场、带掩码的逐体素揭示与主窗口的触发入口都走真实代码；
体渲染会话是真实的 VolumeRenderSession（离屏，不绘制像素），叠加层与时钟用
tests.support.volume_intro 里的替身，所以不需要 OpenGL。
"""
from __future__ import annotations

import hashlib
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np

from bandscope.app.refactored_app import My3DAnalyzer
from bandscope.core.crop_model import CropSelection, apply_selection, missing_samples_mask
from bandscope.extensions.plugin_host import INTRO_SAMPLE_SEED, PluginSession
from bandscope.extensions.plugin_manager import PluginManager
from bandscope.extensions.volume_intro import (
    intro_world_positions,
    reindex_display_arrays,
    sample_intro_targets,
    shifted_origin,
)
from plugins.voxel_swarm_intro.swarm import DEFAULT_EXIT_DURATION, DEFAULT_POINTS
from tests.support.legacy_plugins import build_legacy_package as build_package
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
SHAPE = (24, 24, 30)


class _MemorySettings:
    """替身窗口用的内存设置：默认值读写不落到用户注册表。"""

    def __init__(self):
        self._values = {}

    def value(self, key, default="", type=None):  # noqa: A002 - 与 QSettings.value 同名
        return self._values.get(key, default)

    def setValue(self, key, value):
        self._values[key] = value


class SwarmTransitionFlowTests(unittest.TestCase):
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

        self.data = synthetic_volume(SHAPE)
        self.volume_session, self.plotter = make_volume_session(self.data)
        self.addCleanup(self.plotter.close)
        self.window = make_window(self.volume_session)
        self.window.settings = _MemorySettings()
        self.clock = FakeClock()
        self.overlay = FakeOverlay()
        self.session = PluginSession(
            self.window, manager=self.manager, intro_overlay=self.overlay
        )
        self.addCleanup(self.session.shutdown)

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

        coords = {
            key: np.arange(size, dtype=float) for key, size in zip(("X", "Y", "E"), SHAPE)
        }
        self.full = {
            "view": "3d",
            "data": self.data,
            "coords": coords,
            "full_shape": SHAPE,
        }
        self.cropped = apply_selection(
            self.full, CropSelection("3d", ("X", "Y", "E"), (4, 11, 4, 11, 5, 14))
        )

        # 主窗口桩：过渡触发入口只读这几样东西。
        self.analyzer = My3DAnalyzer.__new__(My3DAnalyzer)
        self.analyzer.plugin_session = self.session
        self.analyzer.volume_session = self.volume_session
        self.analyzer.page_render = SimpleNamespace(get_selected_cmap=lambda: "magma")
        self.analyzer.__dict__["_pending_volume_transition"] = None
        self.analyzer.__dict__["_last_3d_spec"] = None

    # -- 驱动 -----------------------------------------------------------
    def render(self, context):
        """新页首帧渲染之后的样子：当前渲染上下文与体渲染会话都换成新页。"""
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

    def snapshot(self, context, page_id):
        """让会话渲染 context 并导出它的显示数组快照（与主窗口捕获点同一套）。"""
        self.render(context)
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

    def arm(self, kind, other, page_id="home", *, snapshot=None, other_page_id=""):
        """按 on_cut / 切回来源页落下的载荷形状落待播载荷。"""
        payload = {
            "kind": kind,
            "page_id": page_id,
            "other": {
                "data": other["data"],
                "full_shape": other.get("full_shape"),
                "data_bounds": other.get("data_bounds"),
                "page_id": other_page_id,
            },
        }
        if snapshot is not None:
            payload["outgoing"] = snapshot
        self.analyzer.__dict__["_pending_volume_transition"] = payload
        return payload

    def start(self, kind, other, current, page_id="home", *, snapshot=None, other_page_id=""):
        """渲染新页，再由主窗口取走待播载荷；返回宿主里的过渡运行状态。"""
        self.render(current)
        self.arm(kind, other, page_id, snapshot=snapshot, other_page_id=other_page_id)
        self.analyzer._maybe_start_volume_transition(current, SimpleNamespace(page_id=page_id))
        timer = self.session._transition_timer
        if timer is not None:
            timer.stop()
        return self.session._transition

    def buffer(self, run):
        return np.array(run.reveal._channel.buffer, dtype=np.float32, copy=True)

    def start_exit(self):
        return self.start("exit", self.full, self.cropped)

    def start_enter(self):
        return self.start("enter", self.cropped, self.full)

    def tick(self, seconds=0.0):
        if seconds:
            self.clock.advance(seconds)
        self.session._tick_volume_transition()

    def advance_to(self, progress):
        run = self.session._transition
        self.assertIsNotNone(run, "过渡没有在播放")
        elapsed = self.clock.now - run.started_at
        self.tick(max(0.0, run.duration * float(progress) - elapsed) + (1e-6 if progress >= 1.0 else 0.0))

    def digest(self):
        return hashlib.sha1(
            np.ascontiguousarray(self.volume_session.level_data).tobytes()
        ).hexdigest()

    def scalars(self):
        return self.volume_session.volume.mapper.GetInput().GetPointData().GetScalars()

    def removed_mask(self):
        return missing_samples_mask(self.full, self.cropped)

    # -- 退场 -----------------------------------------------------------
    def test_crop_plays_the_exit_on_the_new_page(self):
        run = self.start_exit()
        self.assertIsNotNone(run)
        self.assertEqual(run.kind, "exit")
        self.assertIsNone(run.reveal)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        self.assertAlmostEqual(run.duration, DEFAULT_EXIT_DURATION)
        source = run.source
        self.assertEqual(tuple(source.shape), SHAPE)
        # 第 0 帧：粒子就在被去掉的体素上（与来源页同一套世界坐标）。
        mask = self.removed_mask()
        origin_new, spacing = self.volume_session.world_frame()
        origin_full = shifted_origin(origin_new, (4, 4, 5), spacing)
        flat, weights = sample_intro_targets(
            self.data,
            self.volume_session.level_info,
            count=DEFAULT_POINTS,
            seed=INTRO_SAMPLE_SEED + 1,
            restrict=mask,
        )
        # 抽样点数被亮度下限截断：不超过被去掉的体素数，也不超过插件声明的点数。
        self.assertEqual(source.point_count, flat.size)
        self.assertLessEqual(flat.size, int(mask.sum()))
        self.assertLessEqual(flat.size, DEFAULT_POINTS)
        np.testing.assert_array_equal(np.asarray(source.weights), weights)
        np.testing.assert_allclose(
            self.overlay.last_positions,
            intro_world_positions(flat, SHAPE, origin=origin_full, spacing=spacing),
            rtol=1e-5,
            atol=1e-4,
        )
        self.assertTrue(np.all(mask.reshape(-1)[flat]))

    def test_exit_particles_leave_and_the_data_is_untouched(self):
        self.start_exit()
        # 基准取换页渲染之后：退场不改动新页的原始强度。
        before = self.digest()
        first = self.overlay.last_positions.copy()
        self.advance_to(0.6)
        # 淡出开始之前粒子已经离开被去掉的体素。
        self.assertGreater(
            float(np.linalg.norm(self.overlay.last_positions - first, axis=1).mean()),
            0.0,
        )
        self.advance_to(1.0)
        self.assertIsNone(self.session._transition)
        self.assertIsNone(self.plugin._exit)
        self.assertFalse(self.overlay.active)
        self.assertEqual(self.digest(), before)

    # -- 吸回 -----------------------------------------------------------
    def test_switching_back_lights_only_the_new_voxels(self):
        before = self.digest()
        run = self.start_enter()
        self.assertIsNotNone(run)
        self.assertEqual(run.kind, "enter")
        self.assertIsNotNone(run.reveal)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 2)
        hidden = np.flatnonzero(np.asarray(run.hidden))
        mask = self.removed_mask()
        self.assertTrue(np.array_equal(hidden, np.flatnonzero(mask.ravel(order="F"))))
        alpha = run.reveal.alpha()
        baseline = run.reveal.record["baseline"]
        keep = np.ones(alpha.size, dtype=bool)
        keep[hidden] = False
        np.testing.assert_allclose(alpha[hidden], 0.0, rtol=0, atol=0)
        np.testing.assert_allclose(alpha[keep], baseline[keep], rtol=1e-6, atol=1e-6)
        self.advance_to(1.0)
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        self.assertEqual(self.digest(), before)

    def test_interaction_cancels_the_transition(self):
        run = self.start_enter()
        self.assertIsNotNone(run)
        for _event, callback in list(self.window.plotter.iren.observers.values()):
            callback()
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        self.assertFalse(self.overlay.active)

    def test_two_crops_in_a_row_only_play_the_last(self):
        self.assertIsNotNone(self.start_exit())
        self.assertIsNotNone(self.start_exit())
        self.assertIsNotNone(self.session._transition)
        self.assertEqual(len(self.overlay.frames), 2)

    def test_rotation_preview_cancels_the_transition(self):
        self.assertIsNotNone(self.start_enter())
        self.analyzer.__dict__["_syncing_controls"] = False
        self.analyzer.timeline_bar = SimpleNamespace(get_rotation_angle=lambda: 15.0)
        self.analyzer.core = SimpleNamespace(raw_data=self.data)
        self.analyzer._clear_axis_prefix_cache = lambda: None
        self.analyzer._apply_rotation_actor_preview = lambda angle: True
        self.analyzer.request_refresh = lambda *args, **kwargs: None
        self.analyzer.on_rotation_angle_preview(15.0)
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)

    # -- 主窗口接线 -----------------------------------------------------
    def test_payload_for_another_page_is_dropped(self):
        self.render(self.cropped)
        self.arm("exit", self.full, page_id="other")
        self.analyzer._maybe_start_volume_transition(self.cropped, SimpleNamespace(page_id="home"))
        self.assertIsNone(self.session._transition)
        self.assertIsNone(self.analyzer.__dict__.get("_pending_volume_transition"))

    def test_missing_session_or_failing_begin_never_breaks_rendering(self):
        self.render(self.cropped)
        self.analyzer.plugin_session = None
        self.arm("exit", self.full)
        self.analyzer._maybe_start_volume_transition(self.cropped, SimpleNamespace(page_id="home"))

        class _Boom:
            def begin_volume_transition(self, kind, other):
                raise RuntimeError("boom")

        self.analyzer.plugin_session = _Boom()
        self.arm("exit", self.full)
        self.analyzer._maybe_start_volume_transition(self.cropped, SimpleNamespace(page_id="home"))
        self.assertEqual(self.overlay.frames, [])
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)

    def test_activation_keeps_a_pending_exit_payload_for_the_same_page(self):
        # 裁剪 / 裁空在 add_page 之前就为新页落下退场载荷；激活这一页不能把它清掉。
        analyzer = self.analyzer
        analyzer._compute_render_context = lambda spec: self.cropped
        target = SimpleNamespace(page_id="home")
        analyzer.__dict__["_last_3d_spec"] = None
        analyzer.__dict__["_pending_volume_transition"] = {
            "kind": "exit", "page_id": "home", "other": {}
        }
        analyzer._arm_enter_transition(target)
        payload = analyzer.__dict__.get("_pending_volume_transition")
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "exit")
        # 属于别的页面的旧载荷照常清掉。
        analyzer.__dict__["_pending_volume_transition"] = {
            "kind": "exit", "page_id": "other", "other": {}
        }
        analyzer._arm_enter_transition(target)
        self.assertIsNone(analyzer.__dict__.get("_pending_volume_transition"))

    def test_parent_to_child_activation_arms_the_exit(self):
        analyzer = self.analyzer
        analyzer._compute_render_context = lambda spec: self.full
        parent = SimpleNamespace(page_id="home", source_page_id=None, params={})
        child = SimpleNamespace(
            page_id="cut", source_page_id="home", params={"crop_regions": [{"operation": "crop"}]}
        )
        analyzer.__dict__["_last_3d_spec"] = parent
        analyzer.__dict__["_pending_volume_transition"] = None
        analyzer._arm_page_transition(child)
        payload = analyzer.__dict__.get("_pending_volume_transition")
        self.assertIsNotNone(payload)
        # 装弹只落上一页与 auto 标记；方向等新页首帧按体素差集判定。
        self.assertEqual(payload["kind"], "auto")
        self.assertEqual(payload["page_id"], "cut")
        self.assertEqual(payload["other"]["page_id"], "home")

        # 反方向（子页 → 父页）同样先落 auto，首帧判成吸回。
        analyzer.__dict__["_last_3d_spec"] = child
        analyzer.__dict__["_pending_volume_transition"] = None
        analyzer._arm_page_transition(parent)
        payload = analyzer.__dict__.get("_pending_volume_transition")
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "auto")

        # 无关页面之间不落载荷；裁剪创建时落下的同页退场载荷原样保留。
        analyzer.__dict__["_last_3d_spec"] = SimpleNamespace(page_id="other", params={})
        analyzer.__dict__["_pending_volume_transition"] = None
        analyzer._arm_page_transition(child)
        self.assertIsNone(analyzer.__dict__.get("_pending_volume_transition"))
        analyzer.__dict__["_pending_volume_transition"] = {
            "kind": "exit", "page_id": "cut", "other": {}
        }
        analyzer._arm_page_transition(child)
        self.assertEqual(analyzer.__dict__["_pending_volume_transition"]["kind"], "exit")

    def test_capture_snapshots_the_previous_page_before_the_new_render(self):
        analyzer = self.analyzer
        snapshot = self.snapshot(self.full, "home")
        analyzer.__dict__["_last_3d_spec"] = SimpleNamespace(page_id="home")
        payload = analyzer.__dict__["_pending_volume_transition"] = {
            "kind": "exit",
            "page_id": "cut",
            "other": {
                "data": self.full["data"],
                "full_shape": SHAPE,
                "data_bounds": None,
                "page_id": "home",
            },
        }
        analyzer._capture_pending_transition_display()
        outgoing = payload["outgoing"]
        self.assertIsNotNone(outgoing)
        self.assertEqual(outgoing["page_id"], "home")
        self.assertEqual(outgoing["shape"], SHAPE)
        # 与直接导出的上一页显示数组一致；新页渲染之后快照仍然不变。
        np.testing.assert_array_equal(outgoing["display"], snapshot["display"])
        self.render(self.cropped)
        np.testing.assert_array_equal(payload["outgoing"]["display"], snapshot["display"])

    def test_capture_is_skipped_without_a_transition_plugin_or_a_matching_page(self):
        analyzer = self.analyzer
        analyzer.__dict__["_last_3d_spec"] = SimpleNamespace(page_id="home")
        payload = analyzer.__dict__["_pending_volume_transition"] = {
            "kind": "exit",
            "page_id": "cut",
            "other": {"data": self.full["data"], "page_id": "home"},
        }
        analyzer.plugin_session = None
        analyzer._capture_pending_transition_display()
        self.assertIsNone(payload.get("outgoing"))
        self.assertTrue(payload.get("outgoing_failed"))

        analyzer.plugin_session = self.session
        analyzer.__dict__["_last_3d_spec"] = SimpleNamespace(page_id="elsewhere")
        payload.pop("outgoing_failed", None)
        analyzer._capture_pending_transition_display()
        self.assertIsNone(payload.get("outgoing"))
        self.assertTrue(payload.get("outgoing_failed"))

    def test_exit_with_a_snapshot_starts_from_the_parent_picture(self):
        snapshot = self.snapshot(self.full, "home")
        run = self.start(
            "exit", self.full, self.cropped, page_id="cut",
            snapshot=snapshot, other_page_id="home",
        )
        # 基准取换页渲染之后：过渡不改动新页的原始强度。
        before = self.digest()
        self.assertIsNotNone(run)
        self.assertIsNotNone(run.reveal)
        self.assertTrue(run.morph_active)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 2)
        hidden = np.flatnonzero(np.asarray(run.hidden))
        buffer = self.buffer(run)
        np.testing.assert_array_equal(buffer[hidden], 0.0)
        keep = np.ones(buffer.shape[0], dtype=bool)
        keep[hidden] = False
        expected = reindex_display_arrays(
            snapshot["display"], snapshot["shape"], snapshot["data_bounds"],
            self.cropped["data"].shape, self.cropped["data_bounds"],
        )
        np.testing.assert_allclose(buffer[keep], expected[keep], rtol=1e-6, atol=1e-6)
        self.advance_to(1.0)
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        self.assertEqual(self.digest(), before)

    def test_enter_with_a_snapshot_starts_from_the_child_picture(self):
        snapshot = self.snapshot(self.cropped, "cut")
        self.render(self.full)
        incoming = self.volume_session.export_display_arrays()
        before = self.digest()
        run = self.start(
            "enter", self.cropped, self.full, page_id="home",
            snapshot=snapshot, other_page_id="cut",
        )
        self.assertIsNotNone(run)
        self.assertTrue(run.morph_active)
        hidden = np.flatnonzero(np.asarray(run.hidden))
        buffer = self.buffer(run)
        np.testing.assert_array_equal(buffer[hidden], 0.0)
        keep = np.ones(buffer.shape[0], dtype=bool)
        keep[hidden] = False
        expected = reindex_display_arrays(
            snapshot["display"], snapshot["shape"], snapshot["data_bounds"],
            self.full["data"].shape, self.volume_session.domain()[1],
        )
        np.testing.assert_allclose(buffer[keep], expected[keep], rtol=1e-6, atol=1e-6)
        self.advance_to(1.0)
        self.assertIsNone(self.session._transition)
        self.assertEqual(self.scalars().GetNumberOfComponents(), 1)
        self.assertEqual(self.digest(), before)

    def test_enter_is_armed_only_for_crop_derivatives(self):
        analyzer = self.analyzer
        analyzer._compute_render_context = lambda spec: self.cropped
        target = SimpleNamespace(page_id="home")
        derivative = SimpleNamespace(
            page_id="cut", source_page_id="home", params={"crop_regions": [{"operation": "crop"}]}
        )
        analyzer.__dict__["_last_3d_spec"] = derivative
        analyzer._arm_enter_transition(target)
        payload = analyzer.__dict__.get("_pending_volume_transition")
        self.assertIsNotNone(payload)
        self.assertEqual(payload["kind"], "enter")
        self.assertEqual(payload["page_id"], "home")

        for previous in (
            SimpleNamespace(page_id="cut", source_page_id="other", params={"crop_regions": [{}]}),
            SimpleNamespace(page_id="cut", source_page_id="home", params={}),
            None,
        ):
            with self.subTest(previous=previous):
                analyzer.__dict__["_last_3d_spec"] = previous
                analyzer.__dict__["_pending_volume_transition"] = None
                analyzer._arm_enter_transition(target)
                self.assertIsNone(analyzer.__dict__.get("_pending_volume_transition"))


if __name__ == "__main__":
    unittest.main()
