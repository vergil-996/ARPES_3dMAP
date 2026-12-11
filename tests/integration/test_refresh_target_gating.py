# -*- coding: utf-8 -*-
"""刷新目标判定：切页、关视图、重开视图与切源之后，晚到的后台结果只更新有效目标。

用合成数据与受控延迟任务驱动真实协调器 / 真实后台任务类；不需要真实窗口、OpenGL
或本机实验数据。宿主链路按方法原样搬到一个轻量替身上（不继承 QObject）。
"""
import os
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication, QWidget

from bandscope.app.enhancement_integration import (
    EnhancementInteractionMixin,
    _DisplayStatsTask,
    _EnhancementRoiTask,
)
from bandscope.app.refactored_app import My3DAnalyzer
from bandscope.app.view_surfaces_host import ViewSurfacesMixin
from bandscope.rendering.refresh_pipeline import (
    ComputeResult,
    RefreshCause,
    RefreshCoordinator,
    RenderQuality,
)
from bandscope.ui.result_workspace import ResultWorkspace
from tests.support.pages import HOME_ID, page_spec, reset_workspace_settings


class _SignalStub:
    def __init__(self):
        self.emissions = []

    def emit(self, *args):
        self.emissions.append(args)


class _VolumeCacheStub:
    def __init__(self):
        self.entries = {}

    def get(self, key):
        return self.entries.get(key)

    def put(self, key, value):
        self.entries[key] = value

    def clear(self):
        self.entries.clear()


class _BackendStub:
    def __init__(self):
        self.jobs = []

    def execute(self, job):
        self.jobs.append(job)
        return ComputeResult(value=np.zeros((2, 2, 2, 2), dtype=np.float32), backend="CPU")

    def selected_backend_name(self):
        return "CPU"


class _GatedRoiTask(_EnhancementRoiTask):
    """真正的 ROI 任务，只在放行之后才开算（受控延迟）。"""

    def __init__(self, *args, gate=None):
        super().__init__(*args)
        self.gate = gate

    def run(self):
        if self.gate is not None:
            self.gate.wait(10)
        super().run()


class _GatedStatsTask(_DisplayStatsTask):
    def __init__(self, *args, gate=None):
        super().__init__(*args)
        self.gate = gate

    def run(self):
        if self.gate is not None:
            self.gate.wait(10)
        super().run()


class _GatingHarness(EnhancementInteractionMixin, ViewSurfacesMixin):
    """只带刷新目标判定所需的宿主链路；不继承 QObject，不需要真实窗口。"""

    GLOBAL_DENOISE_PAGE_ID = My3DAnalyzer.GLOBAL_DENOISE_PAGE_ID
    SCOPE_DENOISE_PAGE_PREFIX = My3DAnalyzer.SCOPE_DENOISE_PAGE_PREFIX

    _active_refresh_page_id = My3DAnalyzer._active_refresh_page_id
    _active_refresh_view_id = My3DAnalyzer._active_refresh_view_id
    _active_source_id = My3DAnalyzer._active_source_id
    _active_refresh_target = My3DAnalyzer._active_refresh_target
    _refresh_target_is_current = My3DAnalyzer._refresh_target_is_current
    _has_active_view_for_refresh = My3DAnalyzer._has_active_view_for_refresh
    _schedule_denoise_followup_refresh = My3DAnalyzer._schedule_denoise_followup_refresh
    _adaptive_preview_interval_ms = My3DAnalyzer._adaptive_preview_interval_ms
    _on_refresh_result = My3DAnalyzer._on_refresh_result
    _on_refresh_failed = My3DAnalyzer._on_refresh_failed
    _finish_ui_refresh = My3DAnalyzer._finish_ui_refresh
    _background_jobs_block_exact_refresh = My3DAnalyzer._background_jobs_block_exact_refresh

    def __init__(self, workspace):
        self.left_workspace = workspace
        self.refresh_coordinator = RefreshCoordinator(preview_interval_ms=20, exact_idle_ms=50)
        self.source_namespace = "source-a"
        self.original_raw_data = np.zeros((4, 4, 4, 2), dtype=np.float32)
        self.shared_denoise_version = 0
        self._syncing_controls = False
        self._render_exact_ready = True
        self._last_compute_backend = "CPU"
        self._render_context_page_id = None
        self.rotation_angle = 0.0
        self._last_render_ms = 0.0
        self._computed_volume_cache = _VolumeCacheStub()
        self._axis_prefix_cache = None
        self._second_derivative_volume_cache = None
        self._last_completed_refresh = None
        self._last_refresh_failure = None
        self.backend_manager = _BackendStub()
        self.refreshFailed = _SignalStub()
        self.refreshFinished = _SignalStub()
        self.renders = []
        self.display_caches = []
        self.requested = []
        self.render_statuses = []
        self.export_updates = 0
        self._enhancement_roi_data_cache = {}
        self._enhancement_cache = None
        self._enhancement_roi_token = 0
        self._enhancement_roi_job = None
        self._enhancement_roi_task = None
        self._enhancement_roi_result = None
        self._enhancement_roi_disabled = False
        self._display_stats_token = 0
        self._display_stats_job = None
        # 工作线程回写结果要用这把锁；_ensure_display_stats_transport 只建池子与定时器。
        self._display_stats_lock = threading.Lock()
        self._display_stats_task = None
        self._display_stats_result = None
        self._display_stats_signature = None
        self._display_stats_pending_signature = None

    # ------------------------------------------------------------------ 宿主桩
    def _source_cache_namespace(self):
        return self.source_namespace

    def _capture_3d_camera_position(self, *args):
        return None

    def _update_export_button_states(self):
        self.export_updates += 1

    def _update_render_status(self, state, backend):
        self.render_statuses.append((state, backend))

    def _render_active_page(self, quality, cause=None):
        self.renders.append((quality, cause))

    def _cache_display_fields(self, *args):
        self.display_caches.append(args)

    def _validate_denoise_for_descriptor(self, methods, descriptor):
        return None

    def request_refresh(self, cause, quality=RenderQuality.EXACT, **kwargs):
        self.requested.append((cause, quality, dict(kwargs)))
        return My3DAnalyzer.request_refresh(self, cause, quality, **kwargs)

    # ------------------------------------------------------------------ 辅助
    def make_page_request(self, page_id, *, cause=RefreshCause.PAGE_ACTIVATION):
        """按「此刻」的目标造一个视觉页请求。"""
        view_id, _known = self._active_refresh_view_id()
        return self.refresh_coordinator.make_request(
            page_id, cause, RenderQuality.EXACT, {"rotation_angle": 0.0},
            view_id=view_id, source_id=self._active_source_id(),
        )

    def switch_source(self):
        """切到源乙：命名空间与原始数组身份都换掉，并作废两条后台通道。"""
        self.source_namespace = "source-b"
        self.original_raw_data = np.ones((4, 4, 4, 2), dtype=np.float32)
        self._invalidate_enhancement_roi()
        self._invalidate_display_statistics()


def _volume_result():
    return ComputeResult(
        value={"volume": "VOLUME", "prefix": "PREFIX", "derivative": "DERIVATIVE"},
        backend="GPU",
        metadata={
            "cache_key": ("volume", 1),
            "axis_prefix_key": "axis-key",
            "axis_prefix_page_id": "p1",
            "axis_prefix_axis": 0,
            "derivative_key": "derivative-key",
            "derivative_raw_data": None,
            "derivative_raw_identity": 7,
        },
    )


def process_until(predicate, timeout=6.0):
    app = QApplication.instance()
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        if app is not None:
            app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    return False


class _GatingFixture(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        reset_workspace_settings()
        self.harness = _GatingHarness(None)
        self.harness.left_workspace = self.build_workspace()
        self.addCleanup(self.harness.refresh_coordinator.shutdown)

    def build_workspace(self):
        workspace = ResultWorkspace(
            QWidget(),
            surface_destroyer=lambda view_id: self.harness._cancel_refresh_for_view(view_id),
        )
        workspace.set_home_page(page_spec(HOME_ID, "原始视图", "home", closeable=False))
        workspace.add_page(page_spec("p1", "A 组", source_page_id=HOME_ID))
        workspace.add_page(page_spec("p2", "B 组", source_page_id=HOME_ID))
        # 停在 p1：各用例的「切到 p2」才是一次真正的换页。
        workspace.activate_page("p1")
        return workspace

    def tearDown(self):
        workspace = self.harness.left_workspace
        workspace.hide()
        workspace.deleteLater()


class LateResultAfterPageSwitchTests(_GatingFixture):
    def test_current_result_still_renders_and_writes_caches(self):
        harness = self.harness
        request = harness.make_page_request(harness.left_workspace.current_page_id)

        harness._on_refresh_result(request, _volume_result())

        self.assertEqual(len(harness.renders), 1)
        self.assertEqual(harness._computed_volume_cache.get(("volume", 1)), "VOLUME")
        self.assertEqual(harness._axis_prefix_cache["prefix"], "PREFIX")
        self.assertEqual(harness._second_derivative_volume_cache["data"], "DERIVATIVE")

    def test_late_result_after_page_switch_touches_nothing(self):
        harness = self.harness
        workspace = harness.left_workspace
        request = harness.make_page_request(workspace.current_page_id)
        harness._render_exact_ready = False

        workspace.activate_page("p2")
        harness._on_refresh_result(request, _volume_result())

        self.assertEqual(harness.renders, [])
        self.assertIsNone(harness._computed_volume_cache.get(("volume", 1)))
        self.assertIsNone(harness._axis_prefix_cache)
        self.assertIsNone(harness._second_derivative_volume_cache)
        self.assertEqual(harness.display_caches, [])
        self.assertIsNone(harness._last_completed_refresh)
        self.assertEqual(harness.render_statuses, [])

    def test_late_failure_after_page_switch_keeps_the_new_page_state(self):
        harness = self.harness
        workspace = harness.left_workspace
        request = harness.make_page_request(workspace.current_page_id)

        harness._render_exact_ready = True
        workspace.activate_page("p2")
        harness._on_refresh_failed(request, "旧页失败")

        self.assertTrue(harness._render_exact_ready)
        self.assertEqual(harness.render_statuses, [])
        self.assertEqual(harness.refreshFailed.emissions, [])

    def test_late_result_through_the_real_coordinator_is_dropped(self):
        harness = self.harness
        workspace = harness.left_workspace
        request = harness.make_page_request(workspace.current_page_id)
        gate = threading.Event()

        def work():
            gate.wait(10)
            return _volume_result()

        harness.refresh_coordinator.submit_compute(request, work)
        workspace.activate_page("p2")
        gate.set()

        self.assertTrue(process_until(lambda: harness.refresh_coordinator._running is None))
        self.assertEqual(harness.renders, [])
        self.assertIsNone(harness._computed_volume_cache.get(("volume", 1)))


class ClosedAndReopenedViewTests(_GatingFixture):
    def test_closing_the_last_view_blocks_late_results_and_new_refreshes(self):
        harness = self.harness
        workspace = harness.left_workspace
        page_id = workspace.current_page_id
        view_id = workspace.active_view_id
        request = harness.make_page_request(page_id)

        workspace.close_view(view_id)

        self.assertIsNone(workspace.active_view_id)
        self.assertEqual(workspace.current_page_id, page_id)
        harness._on_refresh_result(request, _volume_result())
        self.assertEqual(harness.renders, [])
        self.assertIsNone(harness._computed_volume_cache.get(("volume", 1)))

        # 已经没有活动视图：视觉页刷新不派发、不渲染。
        harness.request_refresh(RefreshCause.PAGE_ACTIVATION, RenderQuality.EXACT, immediate=True)
        self.assertIsNone(harness.refresh_coordinator._pending_exact)
        self.assertIsNone(harness.refresh_coordinator._pending_preview)
        self.assertEqual(harness.renders, [])

    def test_reopening_the_same_page_with_a_new_view_still_blocks_the_old_request(self):
        harness = self.harness
        workspace = harness.left_workspace
        page_id = workspace.current_page_id
        old_request = harness.make_page_request(page_id)
        workspace.close_view(workspace.active_view_id)

        new_view_id = workspace.open_view_for_page(page_id)

        self.assertIsNotNone(new_view_id)
        harness._on_refresh_result(old_request, _volume_result())
        self.assertEqual(harness.renders, [])
        self.assertIsNone(harness._computed_volume_cache.get(("volume", 1)))

        # 新视图自己的请求照常更新画布。
        new_request = harness.make_page_request(page_id)
        harness._on_refresh_result(new_request, _volume_result())
        self.assertEqual(len(harness.renders), 1)
        self.assertEqual(harness._computed_volume_cache.get(("volume", 1)), "VOLUME")

    def test_closing_a_view_cancels_its_in_flight_refresh(self):
        harness = self.harness
        workspace = harness.left_workspace
        page_id = workspace.current_page_id
        request = harness.make_page_request(page_id)
        gate = threading.Event()

        def work():
            gate.wait(10)
            return _volume_result()

        harness.refresh_coordinator.submit_compute(request, work)
        workspace.close_view(workspace.active_view_id)
        gate.set()

        self.assertTrue(process_until(lambda: harness.refresh_coordinator._running is None))
        self.assertEqual(harness.renders, [])


class CrossSourceLateResultTests(_GatingFixture):
    def test_late_result_from_the_old_source_is_dropped(self):
        harness = self.harness
        request = harness.make_page_request(harness.left_workspace.current_page_id)

        harness.switch_source()
        harness._on_refresh_result(request, _volume_result())

        self.assertEqual(harness.renders, [])
        self.assertIsNone(harness._computed_volume_cache.get(("volume", 1)))
        self.assertIsNone(harness._axis_prefix_cache)
        self.assertIsNone(harness._second_derivative_volume_cache)

        # 源乙自己的请求照常更新。
        fresh = harness.make_page_request(harness.left_workspace.current_page_id)
        harness._on_refresh_result(fresh, _volume_result())
        self.assertEqual(len(harness.renders), 1)

    def test_deferred_denoise_refresh_is_dropped_after_a_source_switch(self):
        harness = self.harness
        harness._schedule_denoise_followup_refresh()

        harness.switch_source()
        process_until(lambda: False, timeout=0.2)

        self.assertEqual(harness.requested, [])
        self.assertIsNone(harness.refresh_coordinator._pending_exact)

    def test_deferred_denoise_refresh_runs_while_the_source_is_unchanged(self):
        harness = self.harness
        harness._schedule_denoise_followup_refresh()

        process_until(lambda: bool(harness.requested), timeout=2.0)

        self.assertEqual(len(harness.requested), 1)
        cause, quality, kwargs = harness.requested[0]
        self.assertEqual(cause, RefreshCause.DENOISE)
        self.assertEqual(quality, RenderQuality.EXACT)
        self.assertTrue(kwargs["immediate"])


class EnhancementBackgroundChannelTests(_GatingFixture):
    def _start_roi_task(self, gate):
        harness = self.harness
        harness._ensure_enhancement_roi_transport()
        harness._enhancement_roi_token += 1
        token = harness._enhancement_roi_token
        task = _GatedRoiTask(
            harness, token, id(harness.original_raw_data), harness.shared_denoise_version,
            [("region-1", (0, 1, 0, 1, 0, 1), "key-1")], [],
            harness.original_raw_data, gate=gate,
        )
        harness._enhancement_roi_job = token
        harness._enhancement_roi_task = task
        harness._enhancement_roi_target = harness._active_refresh_target()
        # 轮询由用例手动触发：定时器会把停好的结果先取走，等待条件就看不到了。
        harness._enhancement_roi_pool.start(task)
        return token

    def _start_stats_task(self, gate):
        harness = self.harness
        harness._ensure_display_stats_transport()
        harness._display_stats_token += 1
        token = harness._display_stats_token
        signature = "stats-signature"
        task = _GatedStatsTask(
            harness, token, signature,
            [(np.arange(16, dtype=np.float32), None, False, False)], gate=gate,
        )
        harness._display_stats_signature = signature
        harness._display_stats_job = token
        harness._display_stats_task = task
        harness._display_stats_target = harness._active_refresh_target()
        # 同上：轮询由用例手动触发。
        harness._display_stats_pool.start(task)
        return token

    def test_page_switch_invalidates_both_channels_and_frees_the_new_page(self):
        harness = self.harness
        workspace = harness.left_workspace
        gate = threading.Event()
        self._start_roi_task(gate)
        self._start_stats_task(gate)
        harness._render_exact_ready = False

        workspace.activate_page("p2")
        # 宿主在切页时统一作废两条后台通道。
        harness._invalidate_enhancement_roi()
        harness._invalidate_display_statistics()
        harness._finish_ui_refresh(harness.make_page_request("p2"), "CPU")

        self.assertTrue(harness._render_exact_ready)

        gate.set()
        self.assertTrue(process_until(lambda: harness._enhancement_roi_result is not None))
        self.assertTrue(process_until(lambda: harness._display_stats_result is not None))
        harness.requested.clear()
        harness._poll_enhancement_roi()
        harness._poll_display_statistics()

        self.assertEqual(harness.requested, [])
        self.assertEqual(harness._enhancement_roi_data_cache, {})

    def test_late_poll_for_another_page_is_dropped_by_target(self):
        harness = self.harness
        workspace = harness.left_workspace
        gate = threading.Event()
        self._start_roi_task(gate)
        self._start_stats_task(gate)

        # 没有显式作废：只靠发起时记下的目标判定。
        workspace.activate_page("p2")
        harness._finish_ui_refresh(harness.make_page_request("p2"), "CPU")
        self.assertTrue(harness._render_exact_ready)

        gate.set()
        self.assertTrue(process_until(lambda: harness._enhancement_roi_result is not None))
        self.assertTrue(process_until(lambda: harness._display_stats_result is not None))
        harness.requested.clear()
        harness._poll_enhancement_roi()
        harness._poll_display_statistics()

        self.assertEqual(harness.requested, [])
        self.assertEqual(harness._enhancement_roi_data_cache, {})

    def test_closing_the_view_invalidates_both_channels(self):
        harness = self.harness
        workspace = harness.left_workspace
        gate = threading.Event()
        self._start_roi_task(gate)
        self._start_stats_task(gate)

        workspace.close_view(workspace.active_view_id)

        self.assertIsNone(harness._enhancement_roi_job)
        self.assertIsNone(harness._display_stats_job)
        gate.set()
        self.assertTrue(process_until(lambda: harness._enhancement_roi_result is not None))
        harness.requested.clear()
        harness._poll_enhancement_roi()
        self.assertEqual(harness.requested, [])

    def test_source_switch_invalidates_both_channels(self):
        harness = self.harness
        gate = threading.Event()
        self._start_roi_task(gate)
        self._start_stats_task(gate)

        harness.switch_source()

        self.assertIsNone(harness._enhancement_roi_job)
        self.assertIsNone(harness._display_stats_job)
        gate.set()
        self.assertTrue(process_until(lambda: harness._display_stats_result is not None))
        harness.requested.clear()
        harness._poll_display_statistics()
        self.assertEqual(harness.requested, [])


if __name__ == "__main__":
    unittest.main()
