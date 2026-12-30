# -*- coding: utf-8 -*-
"""第 2 阶段刷新契约（画布侧）回归：协调合并 / 精确一次 / 过期丢弃 / display_only /
单次提交（G3-017/G3-032）与首帧相机取景（G3-002/G3-003）。"""
from __future__ import annotations

import os
import time
import unittest
from dataclasses import replace
from typing import Any, Mapping

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.canvas.surfaces import BuiltinSurface3D
from bandscope.contracts.canvas import RefreshRequestingCanvas
from bandscope.contracts.errors import ContractError
from bandscope.contracts.services import CORE_CANVAS
from bandscope.core.camera_pose import (
    DEFAULT_AZIMUTH,
    DEFAULT_ELEVATION,
    DEFAULT_ROLL,
    pose_from_vectors,
    vectors_from_pose,
)
from tests.builtin.test_canvas_helpers import (
    ContribPlugin,
    FakeViewController,
    ensure_app,
    install_harness_extension_owners,
    make_page,
    make_volume_snapshot,
)
from tests.support.plugin2_harness import HarnessKernel


def _process_events(rounds: int = 2) -> None:
    app = QApplication.instance() or ensure_app()
    for _ in range(rounds):
        app.processEvents()


def _process_until(predicate, timeout: float = 2.0) -> bool:
    app = QApplication.instance() or ensure_app()
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.004)
    return False


class _FakeDataService:
    """只提供 capture_view_data 的数据服务替身（记录真实取数次数）。"""

    def __init__(self, shape=(6, 5, 4)):
        self.shape = tuple(shape)
        self.capture_calls = 0

    def capture_view_data(self, view_id=None, page_id=None, *, scope="displayed_current", include_source_transforms=True):
        self.capture_calls += 1
        snapshot = make_volume_snapshot(shape=self.shape)
        return replace(snapshot, page_id=page_id or "p-refresh")


class _CaptureProvider:
    """模拟主页：每次 compute 都通过 data.capture_view_data 取快照并整合显示样式。"""

    page_kind = "probe:refresh3d"
    display_name = "刷新三维页"
    requires_source = True
    can_duplicate = True
    surface_kind = "3d"
    export_formats = ()

    def __init__(self):
        self.compute_calls = 0
        self.before_return = None

    def create_initial_params(self, init_args, ctx):
        return dict(init_args or {})

    def compute_render_model(self, page, data, cancel):
        self.compute_calls += 1
        snapshot = data.capture_view_data(
            page_id=str(getattr(page, "page_id", "") or ""), scope="displayed_current"
        )
        provenance = getattr(page, "provenance", None)
        params = provenance.get("params") if isinstance(provenance, Mapping) else {}
        if not isinstance(params, Mapping):
            params = {}
        metadata = dict(getattr(snapshot, "metadata", None) or {})
        style = params.get("display_style")
        if isinstance(style, Mapping):
            metadata["display_style"] = dict(style)
        if "colormap" in params:
            metadata["colormap"] = str(params.get("colormap") or "magma")
        result = replace(snapshot, metadata=metadata)
        hook = self.before_return
        if callable(hook):
            hook(page, data)
        return result

    def create_view_controller(self, view_id, page, parent_widget, ctx):
        return FakeViewController(view_id, page, parent_widget)

    def serialize_page(self, page):
        return {}

    def deserialize_page(self, payload, schema_version):
        return dict(payload or {})

    def export_payload(self, page, format_id, data):
        raise RuntimeError("probe export not implemented")


class _FakeSession:
    def __init__(self):
        self.calls = []

    def render(self, data, levels, opac_mode, **kwargs):
        self.calls.append((np.asarray(data).shape, tuple(levels), opac_mode, dict(kwargs)))


class _CountingPlotter:
    def __init__(self, camera=None):
        self.camera = camera
        self.render_calls = 0

    def render(self):
        self.render_calls += 1


class _FakeCamera:
    def __init__(self):
        self.position = (1.0, 1.0, 1.0)
        self.focal_point = (0.0, 0.0, 0.0)
        self.up = (0.0, 1.0, 0.0)
        self.distance = 1.7
        self.orthogonalize_calls = 0

    def OrthogonalizeViewUp(self):  # noqa: N802 - VTK 命名
        self.orthogonalize_calls += 1


class _FakeRenderer:
    def __init__(self):
        self.clipping_calls = 0

    def ResetCameraClippingRange(self):  # noqa: N802 - VTK 命名
        self.clipping_calls += 1


class _FramingPlotter:
    """按数据形状换算取景（模拟 VTK reset_camera 适配包围盒）。"""

    def __init__(self, surface_ref):
        self.camera = _FakeCamera()
        self.renderer = _FakeRenderer()
        self.render_calls = 0
        self.reset_camera_calls = 0
        self._surface_ref = surface_ref

    def _fit(self):
        shape = tuple(int(v) for v in (self._surface_ref.geometry.shape or (1, 1, 1)))
        focal = tuple((n - 1) / 2.0 for n in shape)
        distance = 2.5 * float(max(max(n - 1, 1) for n in shape))
        return focal, distance

    def reset_camera(self):
        self.reset_camera_calls += 1
        focal, distance = self._fit()
        self.camera.focal_point = focal
        self.camera.distance = distance
        self.camera.position = (focal[0], focal[1], focal[2] + distance)

    def render(self):
        self.render_calls += 1


class _DisplayHook:
    def __init__(self, multiplier):
        self.hook_id = "refresh-hook"
        self.owner_plugin_id = ""
        self.multiplier = np.asarray(multiplier, dtype=np.float64)
        self.calls = 0

    def energy_opacity_multiplier(self, energy_values, display_range):
        self.calls += 1
        return np.asarray(self.multiplier, dtype=np.float64)


def _enable_native(surface: BuiltinSurface3D, *, framing: bool = False):
    session = _FakeSession()
    if framing:
        plotter = _FramingPlotter(surface)
    else:
        plotter = _CountingPlotter(None)
    surface.native_backend = True
    surface.volume_session = session
    surface.plotter = plotter
    return session, plotter


class _ServiceFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def setUp(self):
        self.kernel = HarnessKernel()
        install_harness_extension_owners(self.kernel)
        self.addCleanup(self.kernel.shutdown)
        self.data = _FakeDataService()
        self.provider = _CaptureProvider()
        self.hooks = []
        self.kernel.activate(
            ContribPlugin(service_id="core.data", service_impl=self.data),
            plugin_id="probe.data.refresh",
        )
        self.kernel.activate(
            ContribPlugin(page_types=[self.provider]), plugin_id="probe.refresh.pages"
        )
        self.kernel.activate(CanvasPlugin(), plugin_id="builtin.canvas")
        self.canvas = self.kernel.service(CORE_CANVAS)
        self.page = make_page(
            "p-refresh", "probe:refresh3d", "probe.refresh.pages", source_id="src-1"
        )

    def attach(self, view_id="v-refresh", parent=None):
        self.canvas.attach_view(view_id, self.page, parent if parent is not None else QWidget())
        return self.canvas._views[view_id]


class CanvasRefreshContractTests(_ServiceFixture):
    def test_protocol_declares_request_refresh(self):
        self.assertTrue(callable(getattr(self.canvas, "request_refresh", None)))
        self.assertIn("request_refresh", RefreshRequestingCanvas.__protocol_attrs__)
        with self.assertRaises(ContractError):
            self.canvas.request_refresh("missing", cause="legacy", quality="bogus")

    def test_rotation_drag_previews_actor_then_commit_resamples(self):
        from unittest.mock import patch

        attached = self.attach()
        updated = replace(self.page, provenance={"params": {"rotation_deg": 31.5}})
        self.canvas.notify_page_updated(updated, recompute=False)
        before = self.provider.compute_calls
        with patch.object(attached.surface, "preview_volume_rotation", return_value=True) as preview:
            self.canvas.request_refresh("v-refresh", cause="rotation_drag", quality="preview")
            self.assertTrue(_process_until(lambda: preview.called))
            preview.assert_called_once_with(31.5)
            self.assertEqual(self.provider.compute_calls, before)
            self.canvas.request_refresh("v-refresh", cause="rotation_commit", quality="exact")
            self.assertEqual(self.provider.compute_calls, before + 1)

    def test_large_volume_style_worker_and_exact_release(self):
        import threading
        from unittest.mock import patch
        from bandscope.builtin.display_controls import render_support
        from bandscope.builtin.display_controls.home_page import HomePageProvider
        from bandscope.core.display_style import new_display_style

        self.data.shape = (100, 100, 50)
        attached = self.attach()
        attached.provider = HomePageProvider()
        params = {"display_style": new_display_style(levels=(10, 45, 90))}
        attached.page = replace(attached.page, provenance={"params": params})
        captures = self.data.capture_calls
        ui_thread = threading.get_ident()
        workers = []
        resolve = render_support.resolve_display
        entered, release = threading.Event(), threading.Event()

        def tracked(*args, **kwargs):
            if threading.get_ident() != ui_thread:
                workers.append(threading.get_ident())
                if len(workers) == 4:
                    entered.set()
                    release.wait(3)
            return resolve(*args, **kwargs)

        self.canvas.reset_refresh_metrics()
        coordinator = attached.refresh_coordinator
        # The mapping workers read the backend switch directly. A previous Auto
        # backend must not include cold CUDA compilation in this CPU timing test.
        with patch("bandscope.processing.gpu_display._enabled", False), \
                patch.object(render_support, "resolve_display", tracked):
            self.canvas.request_refresh("v-refresh", cause="levels_drag", quality="preview", display_only=True)
            self.assertTrue(_process_until(lambda: self.canvas.refresh_metrics()["preview_renders"] == 1))
            self.assertEqual(len(workers), 1)
            first = attached.surface._snapshot.metadata["enhancement"]
            params["display_style"] = new_display_style(levels=(15, 50, 85))
            self.canvas.request_refresh("v-refresh", cause="levels_drag", quality="preview", display_only=True)
            self.assertTrue(_process_until(lambda: self.canvas.refresh_metrics()["preview_renders"] == 2))
            second = attached.surface._snapshot.metadata["enhancement"]
            self.assertIs(second["alpha"], first["alpha"])
            self.assertIsNot(second["color"], first["color"])
            params["display_style"] = new_display_style(
                levels=(15, 50, 85), opacity_points=[(0., 0.), (1., 0.5)]
            )
            self.canvas.request_refresh("v-refresh", cause="opacity_drag", quality="preview", display_only=True)
            self.assertTrue(_process_until(lambda: self.canvas.refresh_metrics()["preview_renders"] == 3))
            third = attached.surface._snapshot.metadata["enhancement"]
            self.assertIs(third["color"], second["color"])
            self.assertIsNot(third["alpha"], second["alpha"])
            try:
                self.canvas.request_refresh("v-refresh", cause="opacity_drag", quality="preview", display_only=True)
                self.assertTrue(_process_until(entered.is_set))
                params["display_style"] = new_display_style(levels=(20, 50, 80))
                self.canvas.request_refresh("v-refresh", cause="opacity_commit", quality="exact", display_only=True)
                final = attached.surface._snapshot
                self.assertEqual(final.metadata["display_style"]["levels"], (20, 50, 80))
            finally:
                release.set()
            self.assertTrue(_process_until(lambda: coordinator._running is None))
            self.assertIs(attached.surface._snapshot, final)
            self.assertEqual(self.data.capture_calls, captures)
            self.assertEqual(self.canvas.refresh_metrics()["exact_renders"], 1)

    def test_continuous_drag_presents_progress_while_newer_input_is_pending(self):
        import threading

        attached = self.attach()
        entered, release = threading.Event(), threading.Event()
        frames = []

        def prepare(page, data, snapshot, **kwargs):
            def work():
                entered.set()
                release.wait(3)
                return snapshot
            return work

        self.provider.prepare_volume_preview = prepare
        coordinator = attached.refresh_coordinator
        coordinator.result_ready.connect(lambda request, result: frames.append(request.generation))
        self.canvas.reset_refresh_metrics()
        try:
            self.canvas.request_refresh("v-refresh", cause="levels_drag", quality="preview", display_only=True)
            self.assertTrue(_process_until(entered.is_set))
            for _ in range(8):
                self.canvas.request_refresh("v-refresh", cause="levels_drag", quality="preview", display_only=True)
        finally:
            release.set()
        self.assertTrue(_process_until(lambda: len(frames) == 2))
        self.assertLess(frames[0], frames[1])
        self.assertEqual(self.canvas.refresh_metrics()["preview_renders"], 2)

    def test_volume_style_preview_interval_is_bounded_and_local(self):
        from unittest.mock import patch

        attached = self.attach()
        coordinator = attached.refresh_coordinator
        with patch.object(coordinator, "schedule_preview") as schedule:
            for elapsed, expected in ((1, 66), (137, 137), (600, 250)):
                attached.last_style_render_ms = elapsed
                self.canvas.request_refresh("v-refresh", cause="levels_drag", quality="preview", display_only=True)
                self.assertEqual(schedule.call_args.kwargs["preview_interval_ms"], expected)
            self.assertEqual(coordinator.preview_interval_ms, 66)

    def test_preview_requests_coalesce_and_reuse_cached_snapshot(self):
        attached = self.attach()
        coordinator = self.canvas.refresh_coordinator("v-refresh")
        self.assertIsNotNone(coordinator)
        coordinator.preview_interval_ms = 15
        before_compute = self.provider.compute_calls
        before_captures = self.data.capture_calls
        self.assertEqual(before_compute, 1)
        # 首次 3D 渲染含一次 volume_events 的源空间轴缓存抓取。
        self.assertEqual(before_captures, 2)
        self.canvas.reset_refresh_metrics()

        for _ in range(12):
            self.canvas.request_refresh(
                "v-refresh", cause="levels_drag", quality="preview", display_only=False
            )
        # 尚未到派发间隔：无同步渲染。
        self.assertEqual(self.provider.compute_calls, before_compute)
        self.assertEqual(self.data.capture_calls, before_captures)
        self.assertTrue(_process_until(lambda: self.canvas.refresh_metrics()["preview_renders"] >= 1))
        _process_events(4)
        time.sleep(0.06)
        _process_events(4)
        metrics = self.canvas.refresh_metrics()
        self.assertEqual(metrics["preview_renders"], 1)
        self.assertGreaterEqual(metrics["coalesced_previews"], 11)
        self.assertEqual(metrics["exact_renders"], 0)
        self.assertEqual(self.provider.compute_calls, before_compute + 1)
        # 预览走缓存快照回放，不重新 capture_view_data。
        self.assertEqual(self.data.capture_calls, before_captures)
        self.assertGreaterEqual(metrics["snapshot_replays"], 1)
        self.assertEqual(attached.surface._snapshot.kind.name, "VOLUME_3D")
        del coordinator

    def test_release_exact_cancels_pending_preview_and_renders_once(self):
        self.attach()
        coordinator = self.canvas.refresh_coordinator("v-refresh")
        coordinator.preview_interval_ms = 200
        before_compute = self.provider.compute_calls
        before_captures = self.data.capture_calls
        self.canvas.reset_refresh_metrics()
        for _ in range(9):
            self.canvas.request_refresh(
                "v-refresh", cause="opacity_drag", quality="preview", display_only=True
            )
        self.canvas.request_refresh(
            "v-refresh", cause="opacity_commit", quality="exact", display_only=True
        )
        metrics = self.canvas.refresh_metrics()
        self.assertEqual(metrics["exact_renders"], 1)
        self.assertEqual(metrics["preview_renders"], 0)
        self.assertEqual(metrics["dropped_superseded"], 1)
        self.assertEqual(self.provider.compute_calls, before_compute + 1)
        self.assertEqual(self.data.capture_calls, before_captures)
        # 取消的预览定时器不再派发。
        _process_events(4)
        time.sleep(0.25)
        _process_events(4)
        self.assertEqual(self.canvas.refresh_metrics()["preview_renders"], 0)
        self.assertEqual(self.provider.compute_calls, before_compute + 1)

    def test_preview_then_release_renders_preview_once_and_exact_once(self):
        self.attach()
        coordinator = self.canvas.refresh_coordinator("v-refresh")
        coordinator.preview_interval_ms = 10
        before_compute = self.provider.compute_calls
        self.canvas.reset_refresh_metrics()
        for _ in range(5):
            self.canvas.request_refresh(
                "v-refresh", cause="opacity_drag", quality="preview", display_only=True
            )
        self.assertTrue(_process_until(lambda: self.canvas.refresh_metrics()["preview_renders"] == 1))
        self.assertEqual(self.provider.compute_calls, before_compute + 1)
        self.canvas.request_refresh(
            "v-refresh", cause="opacity_commit", quality="exact", display_only=True
        )
        metrics = self.canvas.refresh_metrics()
        self.assertEqual(metrics["preview_renders"], 1)
        self.assertEqual(metrics["exact_renders"], 1)
        self.assertEqual(self.provider.compute_calls, before_compute + 2)

    def test_display_only_never_captures_and_reuses_cached_snapshot(self):
        attached = self.attach()
        baseline_captures = self.data.capture_calls
        self.assertEqual(baseline_captures, 2)
        updated = replace(
            self.page,
            provenance={"params": {"display_style": {"levels": (0.0, 60.0, 100.0)}}},
        )
        self.canvas.notify_page_updated(updated, recompute=False)
        self.assertEqual(self.provider.compute_calls, 1)
        self.assertEqual(self.data.capture_calls, baseline_captures)
        self.canvas.reset_refresh_metrics()
        self.canvas.request_refresh(
            "v-refresh", cause="levels_commit", quality="exact", display_only=True
        )
        metrics = self.canvas.refresh_metrics()
        self.assertEqual(self.data.capture_calls, baseline_captures)
        self.assertEqual(self.provider.compute_calls, 2)
        self.assertEqual(metrics["exact_renders"], 1)
        self.assertEqual(metrics["display_only_renders"], 1)
        self.assertGreaterEqual(metrics["snapshot_replays"], 1)
        self.assertEqual(attached.surface.display_style["levels"], (0.0, 60.0, 100.0))
        # 缓存缺失时 display_only 丢弃且绝不触发 capture。
        self.canvas._view_display_cache.pop("v-refresh", None)
        before_compute = self.provider.compute_calls
        self.canvas.request_refresh(
            "v-refresh", cause="levels_commit", quality="exact", display_only=True
        )
        metrics = self.canvas.refresh_metrics()
        self.assertEqual(metrics["dropped_no_cache"], 1)
        self.assertEqual(self.data.capture_calls, baseline_captures)
        self.assertEqual(self.provider.compute_calls, before_compute)

    def test_preview_with_data_param_change_refreshes_capture(self):
        self.attach()
        coordinator = self.canvas.refresh_coordinator("v-refresh")
        coordinator.preview_interval_ms = 10
        updated = replace(self.page, provenance={"params": {"frame_index": 2}})
        self.canvas.notify_page_updated(updated, recompute=False)
        baseline_captures = self.data.capture_calls
        self.assertEqual(baseline_captures, 2)
        self.canvas.reset_refresh_metrics()
        self.canvas.request_refresh("v-refresh", cause="timeline_drag", quality="preview")
        self.assertTrue(_process_until(lambda: self.canvas.refresh_metrics()["preview_renders"] == 1))
        # 数据相关参数变化：预览合并后仍需取新帧（不得回放旧帧）。
        self.assertEqual(self.data.capture_calls, baseline_captures + 1)
        self.assertEqual(self.canvas.refresh_metrics()["snapshot_replays"], 0)

    def test_stale_result_discarded_on_view_close(self):
        self.attach()
        coordinator = self.canvas.refresh_coordinator("v-refresh")
        coordinator.preview_interval_ms = 20
        before_compute = self.provider.compute_calls
        self.canvas.reset_refresh_metrics()
        self.canvas.request_refresh("v-refresh", cause="levels_drag", quality="preview")
        self.canvas.detach_view("v-refresh")
        self.assertEqual(self.canvas.refresh_metrics()["dropped_closed"], 1)
        time.sleep(0.08)
        _process_events(4)
        self.assertEqual(self.provider.compute_calls, before_compute)
        self.assertEqual(self.canvas.refresh_metrics()["preview_renders"], 0)
        # 已关闭视图后续请求静默丢弃。
        self.canvas.request_refresh("v-refresh", cause="levels_commit", quality="exact")
        self.assertGreaterEqual(self.canvas.refresh_metrics()["dropped_closed"], 2)

    def test_stale_pending_discarded_on_source_switch(self):
        attached = self.attach()
        coordinator = self.canvas.refresh_coordinator("v-refresh")
        coordinator.preview_interval_ms = 20
        before_compute = self.provider.compute_calls
        self.canvas.reset_refresh_metrics()
        self.canvas.request_refresh(
            "v-refresh", cause="levels_drag", quality="preview", source_id="src-1"
        )
        switched = replace(self.page, source_id="src-2")
        self.canvas.notify_page_updated(switched, recompute=False)
        self.assertEqual(self.canvas.refresh_metrics()["dropped_stale"], 1)
        time.sleep(0.08)
        _process_events(4)
        self.assertEqual(self.provider.compute_calls, before_compute)
        self.assertEqual(self.canvas.refresh_metrics()["preview_renders"], 0)
        # 目标源已切换：带旧 source_id / 旧 page_id 的刷新直接丢弃。
        self.canvas.request_refresh(
            "v-refresh", cause="levels_commit", quality="exact", source_id="src-1"
        )
        self.canvas.request_refresh(
            "v-refresh", cause="levels_commit", quality="exact", page_id="p-other"
        )
        self.assertGreaterEqual(self.canvas.refresh_metrics()["dropped_stale"], 3)
        self.assertEqual(self.provider.compute_calls, before_compute)
        self.assertIs(self.canvas._views["v-refresh"], attached)

    def test_stale_result_discarded_when_page_switches_during_compute(self):
        attached = self.attach()
        old_snapshot = attached.surface._snapshot
        published = []
        original_publish = self.canvas._publish_topic
        self.canvas._publish_topic = lambda topic, payload: published.append((topic, dict(payload)))  # type: ignore
        self.addCleanup(setattr, self.canvas, "_publish_topic", original_publish)

        def _switch_page(_page, _data):
            self.provider.before_return = None
            attached.page = replace(attached.page, page_id="p-new")

        self.provider.before_return = _switch_page
        before_compute = self.provider.compute_calls
        self.canvas.reset_refresh_metrics()
        self.canvas.request_refresh("v-refresh", cause="levels_commit", quality="exact", display_only=True)
        metrics = self.canvas.refresh_metrics()
        self.assertEqual(self.provider.compute_calls, before_compute + 1)
        self.assertEqual(metrics["dropped_stale"], 1)
        self.assertEqual(metrics["renders"], 0)
        # 过期结果：不绘制、不发布 view_rendered。
        self.assertIs(attached.surface._snapshot, old_snapshot)
        self.assertFalse(any(topic == "builtin.canvas.view_rendered" for topic, _ in published))

    def test_single_logical_update_submits_one_volume_and_one_plotter_render(self):
        attached = self.attach()
        session, plotter = _enable_native(attached.surface)
        before_compute = self.provider.compute_calls
        self.canvas.reset_refresh_metrics()

        self.canvas.refresh_view("v-refresh")
        self.assertEqual(self.provider.compute_calls, before_compute + 1)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(plotter.render_calls, 1)
        self.assertEqual(attached.surface.volume_render_count, 1)
        self.assertEqual(attached.surface.plotter_render_count, 1)

        updated = replace(self.page, title="updated")
        self.canvas.notify_page_updated(updated)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(plotter.render_calls, 2)
        self.assertEqual(self.provider.compute_calls, before_compute + 2)
        # 页面更新事件已按最终参数出图：紧随其后的显式精确刷新不再重复计算。
        self.canvas.refresh_view("v-refresh")
        self.assertEqual(self.provider.compute_calls, before_compute + 2)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(plotter.render_calls, 2)
        self.assertEqual(self.canvas.refresh_metrics()["deduplicated"], 1)
        # 下一次显式刷新恢复重算（refresh_view 行为不变）。
        self.canvas.refresh_view("v-refresh")
        self.assertEqual(self.provider.compute_calls, before_compute + 3)
        self.assertEqual(len(session.calls), 3)
        self.assertEqual(plotter.render_calls, 3)
        self.assertEqual(self.canvas.refresh_metrics()["volume_renders"], 3)
        self.assertEqual(self.canvas.refresh_metrics()["plotter_renders"], 3)

    def test_subscribe_refresh_status_returns_none_without_coordinator(self):
        self.assertIsNone(self.canvas.subscribe_refresh_status("missing", lambda *_a: None))
        self.assertIsNone(
            self.canvas.subscribe_refresh_status(
                "missing", lambda *_a: None, lambda *_a: None
            )
        )

    def test_subscribe_refresh_status_delivers_status_failed_and_disconnects(self):
        self.attach()
        coordinator = self.canvas.refresh_coordinator("v-refresh")
        self.assertIsNotNone(coordinator)
        statuses = []
        failures = []
        handle = self.canvas.subscribe_refresh_status(
            "v-refresh",
            lambda phase, backend: statuses.append((phase, backend)),
            lambda request, message: failures.append((request, message)),
        )
        self.assertIsNotNone(handle)
        coordinator.status_changed.emit("preview", "")
        coordinator.status_changed.emit("computing", "")
        coordinator.failed.emit(object(), "boom")
        self.assertEqual(statuses, [("preview", ""), ("computing", "")])
        self.assertEqual(len(failures), 1)
        self.assertEqual(failures[0][1], "boom")

        handle.release()
        handle.release()
        coordinator.status_changed.emit("complete", "CPU")
        coordinator.failed.emit(object(), "again")
        self.assertEqual(statuses, [("preview", ""), ("computing", "")])
        self.assertEqual(len(failures), 1)

        # 释放旧订阅不影响后续新订阅。
        statuses2 = []
        handle2 = self.canvas.subscribe_refresh_status(
            "v-refresh", lambda phase, backend: statuses2.append((phase, backend))
        )
        self.assertIsNotNone(handle2)
        coordinator.status_changed.emit("complete", "CPU")
        self.assertEqual(statuses2, [("complete", "CPU")])
        handle2.release()

    def test_sync_exact_refresh_completes_computing_status(self):
        self.attach()
        statuses = []
        handle = self.canvas.subscribe_refresh_status(
            "v-refresh",
            lambda phase, backend: statuses.append((phase, backend)),
        )
        self.assertIsNotNone(handle)
        self.addCleanup(handle.release)

        self.canvas.request_refresh("v-refresh", cause="page_updated", quality="exact")
        self.assertEqual(statuses, [("computing", ""), ("complete", "")])

        # 计算异常时状态应落回 failed，而不是永久停在 computing。
        statuses.clear()
        original_compute = self.provider.compute_render_model

        def _boom(*_args, **_kwargs):
            raise RuntimeError("boom")

        self.provider.compute_render_model = _boom
        try:
            self.canvas.request_refresh("v-refresh", cause="page_updated", quality="exact")
        finally:
            self.provider.compute_render_model = original_compute
        self.assertEqual(statuses, [("computing", ""), ("failed", "")])

    def test_unchanged_opacity_multiplier_skips_render(self):
        hook = _DisplayHook(np.linspace(0.5, 1.5, 4))
        self.hooks.append(hook)
        self.kernel.activate(
            ContribPlugin(volume_hooks=[hook]), plugin_id="probe.refresh.hooks"
        )
        attached = self.attach()
        session, plotter = _enable_native(attached.surface)
        self.canvas.reset_refresh_metrics()
        self.canvas.refresh_view("v-refresh")
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(plotter.render_calls, 1)
        calls_before = int(hook.calls)
        # 倍率数组未变化：钩子仍被求值，但不得重新渲染。
        self.assertEqual(self.canvas.refresh_volume_display(), 1)
        self.assertGreater(int(hook.calls), calls_before)
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(plotter.render_calls, 1)
        # 倍率变化才重新渲染一次。
        hook.multiplier = np.linspace(0.2, 0.8, 4)
        self.assertEqual(self.canvas.refresh_volume_display(), 1)
        self.assertEqual(len(session.calls), 2)
        self.assertEqual(plotter.render_calls, 2)
        self.assertEqual(attached.surface.volume_render_count, 2)
        self.assertEqual(attached.surface.plotter_render_count, 2)


class FirstFrameCameraFramingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = ensure_app()

    def _surface(self, *, shape=(6, 5, 4), metadata=None, page_id="p-cam"):
        surface = BuiltinSurface3D(view_id="v-cam")
        self.addCleanup(surface.dispose)
        surface.set_page_context(page_id)
        snapshot = make_volume_snapshot(shape=shape)
        if metadata:
            snapshot = replace(snapshot, metadata=dict(metadata))
        surface.set_render_model(snapshot)
        session, plotter = _enable_native(surface, framing=True)
        return surface, session, plotter, snapshot

    def test_first_render_frames_data_with_default_orientation_and_clipping(self):
        surface, session, plotter, _snapshot = self._surface(shape=(6, 5, 4))
        surface.refresh_axis_titles()
        self.assertEqual(len(session.calls), 1)
        self.assertEqual(plotter.reset_camera_calls, 1)
        self.assertEqual(plotter.render_calls, 1)
        camera = plotter.camera
        expected_focal = ((6 - 1) / 2.0, (5 - 1) / 2.0, (4 - 1) / 2.0)
        expected_distance = 2.5 * 5.0
        np.testing.assert_allclose(camera.focal_point, expected_focal, atol=1e-9)
        self.assertAlmostEqual(camera.distance, expected_distance, places=9)
        # 默认等轴朝向：由 position / focal / up 还原的位姿与默认常量一致。
        pose = pose_from_vectors(camera.position, camera.focal_point, camera.up)
        self.assertAlmostEqual(pose.azimuth % 360.0, DEFAULT_AZIMUTH % 360.0, places=5)
        self.assertAlmostEqual(pose.elevation, DEFAULT_ELEVATION, places=5)
        self.assertAlmostEqual(pose.roll, DEFAULT_ROLL, places=5)
        self.assertAlmostEqual(pose.distance, expected_distance, places=6)
        self.assertGreaterEqual(plotter.renderer.clipping_calls, 1)

    def test_same_domain_display_refresh_preserves_camera(self):
        surface, _session, plotter, snapshot = self._surface(shape=(6, 5, 4))
        surface.refresh_axis_titles()
        self.assertEqual(plotter.reset_camera_calls, 1)
        plotter.camera.position = (12.0, -7.0, 3.0)
        plotter.camera.up = (0.0, 0.0, 1.0)
        surface.set_render_model(replace(snapshot, metadata={"colormap": "viridis"}))
        self.assertEqual(plotter.reset_camera_calls, 1)
        self.assertEqual(tuple(plotter.camera.position), (12.0, -7.0, 3.0))
        self.assertEqual(plotter.render_calls, 2)

    def test_bounds_change_resets_camera_initialization_and_reframes(self):
        surface, _session, plotter, _snapshot = self._surface(shape=(6, 5, 4))
        surface.refresh_axis_titles()
        self.assertEqual(plotter.reset_camera_calls, 1)
        new_snapshot = make_volume_snapshot(shape=(8, 4, 6))
        surface.set_render_model(new_snapshot)
        self.assertEqual(plotter.reset_camera_calls, 2)
        np.testing.assert_allclose(
            plotter.camera.focal_point, ((8 - 1) / 2.0, (4 - 1) / 2.0, (6 - 1) / 2.0), atol=1e-9
        )
        self.assertAlmostEqual(plotter.camera.distance, 2.5 * 7.0, places=9)
        self.assertGreaterEqual(plotter.renderer.clipping_calls, 2)

    def test_source_change_resets_camera_initialization(self):
        surface, _session, plotter, snapshot = self._surface(shape=(6, 5, 4))
        surface.refresh_axis_titles()
        self.assertEqual(plotter.reset_camera_calls, 1)
        surface.set_render_model(replace(snapshot, source_id="src-new"))
        self.assertEqual(plotter.reset_camera_calls, 2)

    def test_page_change_resets_camera_initialization(self):
        surface, _session, plotter, _snapshot = self._surface(shape=(6, 5, 4))
        surface.refresh_axis_titles()
        self.assertEqual(plotter.reset_camera_calls, 1)
        surface.set_page_context("p-other")
        self.assertFalse(surface._camera_initialized)
        self.assertEqual(plotter.reset_camera_calls, 1)
        surface.refresh_axis_titles()
        self.assertEqual(plotter.reset_camera_calls, 2)

    def test_stored_pose_applied_with_clipping_range_reset(self):
        pose = {"azimuth": 120.0, "elevation": 30.0, "roll": 15.0, "distance": 250.0}
        surface, _session, plotter, _snapshot = self._surface(
            shape=(6, 5, 4), metadata={"camera_pose": pose}
        )
        surface.refresh_axis_titles()
        camera = plotter.camera
        expected_focal = ((6 - 1) / 2.0, (5 - 1) / 2.0, (4 - 1) / 2.0)
        np.testing.assert_allclose(camera.focal_point, expected_focal, atol=1e-9)
        actual = pose_from_vectors(camera.position, camera.focal_point, camera.up)
        self.assertAlmostEqual(actual.azimuth % 360.0, 120.0, places=5)
        self.assertAlmostEqual(actual.elevation, 30.0, places=5)
        self.assertAlmostEqual(actual.roll, 15.0, places=5)
        self.assertAlmostEqual(actual.distance, 250.0, places=5)
        self.assertEqual(plotter.reset_camera_calls, 1)
        self.assertGreaterEqual(plotter.renderer.clipping_calls, 1)
        clipping_before = plotter.renderer.clipping_calls
        expected_position, expected_up = vectors_from_pose(
            120.0, 30.0, 15.0, 250.0, expected_focal
        )
        np.testing.assert_allclose(camera.position, expected_position, atol=1e-9)
        np.testing.assert_allclose(camera.up, expected_up, atol=1e-9)
        # 相同域再次应用已保存位姿：仍重设裁剪范围。
        surface.refresh_axis_titles()
        self.assertEqual(plotter.reset_camera_calls, 1)
        self.assertGreater(plotter.renderer.clipping_calls, clipping_before)


if __name__ == "__main__":
    unittest.main()
