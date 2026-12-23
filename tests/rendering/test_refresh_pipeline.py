import time
import unittest
from unittest.mock import patch

from PyQt5.QtCore import QCoreApplication

from bandscope.rendering.refresh_pipeline import (
    ComputeResult,
    RefreshCause,
    RefreshCoordinator,
    RefreshRequest,
    RefreshTarget,
    RenderQuality,
)


def process_until(predicate, timeout=1.5):
    app = QCoreApplication.instance() or QCoreApplication([])
    deadline = time.perf_counter() + timeout
    while time.perf_counter() < deadline:
        app.processEvents()
        if predicate():
            return True
        time.sleep(0.002)
    return False


class RefreshCoordinatorTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_interactive_pair_dispatches_preview_then_exact(self):
        coordinator = RefreshCoordinator(preview_interval_ms=12, exact_idle_ms=35)
        dispatched = []
        coordinator.dispatch_requested.connect(lambda request: dispatched.append(request.quality))
        preview, exact = coordinator.make_quality_pair("home", RefreshCause.ANALYSIS)
        coordinator.schedule_interactive(preview, exact)
        self.assertTrue(process_until(lambda: len(dispatched) == 2))
        self.assertEqual(dispatched, [RenderQuality.PREVIEW, RenderQuality.EXACT])
        coordinator.shutdown()

    def test_one_interaction_can_use_a_faster_preview_interval(self):
        coordinator = RefreshCoordinator(preview_interval_ms=66, exact_idle_ms=180)
        preview, exact = coordinator.make_quality_pair("home", RefreshCause.ANALYSIS)

        coordinator.schedule_interactive(
            preview,
            exact,
            preview_interval_ms=33,
        )

        self.assertEqual(coordinator._preview_timer.interval(), 33)
        self.assertEqual(coordinator.preview_interval_ms, 66)
        coordinator.shutdown()

    def test_latest_preview_wins_during_66ms_coalescing(self):
        coordinator = RefreshCoordinator(preview_interval_ms=20, exact_idle_ms=50)
        dispatched = []
        coordinator.dispatch_requested.connect(lambda request: dispatched.append(request.generation))
        first = coordinator.make_request("home", RefreshCause.DATA_SOURCE, RenderQuality.PREVIEW)
        coordinator.schedule_preview(first)
        second = coordinator.make_request("home", RefreshCause.DATA_SOURCE, RenderQuality.PREVIEW)
        coordinator.schedule_preview(second)
        self.assertTrue(process_until(lambda: bool(dispatched)))
        self.assertEqual(dispatched, [second.generation])
        coordinator.shutdown()

    def test_next_preview_delay_is_measured_from_previous_frame_start(self):
        coordinator = RefreshCoordinator(preview_interval_ms=250, exact_idle_ms=1000)
        coordinator._last_preview_started_at = 100.0
        request = coordinator.make_request("home", RefreshCause.TRANSFER_FUNCTION, RenderQuality.PREVIEW)
        with patch("bandscope.rendering.refresh_pipeline.time.monotonic", return_value=100.2):
            coordinator.schedule_preview(request)
        self.assertEqual(coordinator._preview_timer.interval(), 50)
        coordinator._preview_timer.stop()
        with patch("bandscope.rendering.refresh_pipeline.time.monotonic", return_value=100.4):
            coordinator.schedule_preview(request)
        self.assertEqual(coordinator._preview_timer.interval(), 0)
        coordinator.shutdown()

    def test_exact_frame_cancels_older_pending_preview(self):
        coordinator = RefreshCoordinator(preview_interval_ms=250, exact_idle_ms=30)
        dispatched = []
        coordinator.dispatch_requested.connect(lambda request: dispatched.append(request.quality))
        preview, exact = coordinator.make_quality_pair("home", RefreshCause.TRANSFER_FUNCTION)
        coordinator.schedule_interactive(preview, exact)
        self.assertTrue(process_until(lambda: bool(dispatched)))
        self.assertEqual(dispatched, [RenderQuality.EXACT])
        self.assertFalse(coordinator._preview_timer.isActive())
        self.assertIsNone(coordinator._pending_preview)
        coordinator.shutdown()

    def test_immediate_release_cancels_pending_interactive_preview(self):
        coordinator = RefreshCoordinator(preview_interval_ms=250, exact_idle_ms=1000)
        dispatched = []
        coordinator.dispatch_requested.connect(lambda request: dispatched.append(request.quality))
        preview, exact = coordinator.make_quality_pair("home", RefreshCause.TRANSFER_FUNCTION)
        coordinator.schedule_interactive(preview, exact)
        coordinator.schedule_exact(exact, immediate=True)
        self.assertEqual(dispatched, [RenderQuality.EXACT])
        self.assertFalse(coordinator._preview_timer.isActive())
        self.assertIsNone(coordinator._pending_preview)
        coordinator.shutdown()

    def test_completed_preview_is_presented_while_newer_drag_is_pending(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        delivered = []
        coordinator.result_ready.connect(
            lambda request, _result: delivered.append(request.generation)
        )
        first, _exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.submit_compute(
            first,
            lambda: (time.sleep(0.04) or ComputeResult(value=1)),
        )
        second, second_exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.schedule_interactive(second, second_exact)

        self.assertTrue(process_until(lambda: coordinator._running is None and delivered))
        self.assertEqual(delivered, [first.generation])
        coordinator.shutdown()

    def test_exact_release_blocks_an_older_preview_result(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        delivered = []
        coordinator.result_ready.connect(
            lambda request, _result: delivered.append(request.generation)
        )
        first, _exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.submit_compute(
            first,
            lambda: (time.sleep(0.04) or ComputeResult(value=1)),
        )
        second, second_exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.schedule_interactive(second, second_exact)
        coordinator.schedule_exact(second_exact, immediate=True)

        self.assertTrue(process_until(lambda: coordinator._running is None))
        self.assertEqual(delivered, [])
        coordinator.shutdown()

    def test_older_preview_does_not_replace_a_newer_presented_frame(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        delivered = []
        coordinator.result_ready.connect(
            lambda request, _result: delivered.append(request.generation)
        )
        first, _exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.submit_compute(
            first,
            lambda: (time.sleep(0.04) or ComputeResult(value=1)),
        )
        second, second_exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.schedule_interactive(second, second_exact)
        coordinator.mark_presented(second)

        self.assertTrue(process_until(lambda: coordinator._running is None))
        self.assertEqual(delivered, [])
        coordinator.shutdown()

    def test_late_preview_from_another_interaction_is_not_presented(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        delivered = []
        coordinator.result_ready.connect(
            lambda request, _result: delivered.append(request.generation)
        )
        first, _exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.submit_compute(
            first,
            lambda: (time.sleep(0.04) or ComputeResult(value=1)),
        )
        second, second_exact = coordinator.make_quality_pair("home", RefreshCause.DATA_SOURCE)
        coordinator.schedule_interactive(second, second_exact)

        self.assertTrue(process_until(lambda: coordinator._running is None))
        self.assertEqual(delivered, [])
        coordinator.shutdown()

    def test_cancel_blocks_old_preview_but_not_the_next_rotation(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        delivered = []
        coordinator.result_ready.connect(
            lambda request, _result: delivered.append(request.generation)
        )
        first, _exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.submit_compute(
            first,
            lambda: (time.sleep(0.04) or ComputeResult(value=1)),
        )
        coordinator.cancel_page("home")
        self.assertTrue(process_until(lambda: coordinator._running is None))
        self.assertEqual(delivered, [])

        second, second_exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.submit_compute(
            second,
            lambda: (time.sleep(0.04) or ComputeResult(value=2)),
        )
        third, third_exact = coordinator.make_quality_pair("home", RefreshCause.ROTATION)
        coordinator.schedule_interactive(third, third_exact)
        self.assertTrue(process_until(lambda: coordinator._running is None and delivered))
        self.assertEqual(delivered, [second.generation])
        coordinator.shutdown()

    def test_running_task_keeps_only_latest_pending_result(self):
        coordinator = RefreshCoordinator()
        delivered = []
        coordinator.result_ready.connect(lambda request, _result: delivered.append(request.generation))
        first = coordinator.make_request("home", RefreshCause.ROTATION, RenderQuality.EXACT)
        coordinator.submit_compute(
            first,
            lambda: (time.sleep(0.04) or ComputeResult(value=1)),
        )
        second = coordinator.make_request("home", RefreshCause.ROTATION, RenderQuality.EXACT)
        coordinator.submit_compute(second, lambda: ComputeResult(value=2))
        self.assertTrue(process_until(lambda: coordinator._running is None and delivered))
        self.assertEqual(delivered, [second.generation])
        coordinator.shutdown()


class RefreshTargetTests(unittest.TestCase):
    def test_same_page_view_and_source_matches(self):
        target = RefreshTarget("p1", view_id="v1", source_id="s1")

        self.assertTrue(target.matches(RefreshTarget("p1", view_id="v1", source_id="s1")))

    def test_page_view_or_source_mismatch_does_not_match(self):
        target = RefreshTarget("p1", view_id="v1", source_id="s1")

        self.assertFalse(target.matches(RefreshTarget("p2", view_id="v1", source_id="s1")))
        self.assertFalse(target.matches(RefreshTarget("p1", view_id="v2", source_id="s1")))
        self.assertFalse(target.matches(RefreshTarget("p1", view_id="v1", source_id="s2")))
        self.assertFalse(target.matches(None))

    def test_request_for_a_view_never_matches_when_no_view_is_active(self):
        target = RefreshTarget("p1", view_id="v1")

        self.assertFalse(target.matches(RefreshTarget("p1", view_id=None)))
        # 不带视图 / 源的请求只按页面判定。
        self.assertTrue(RefreshTarget("p1").matches(RefreshTarget("p1", view_id=None)))

    def test_request_keeps_the_five_argument_construction_and_exposes_its_target(self):
        request = RefreshRequest(7, "p1", RefreshCause.ANALYSIS, RenderQuality.EXACT, {"a": 1})

        self.assertEqual(request.generation, 7)
        self.assertEqual(request.snapshot, {"a": 1})
        self.assertIsNone(request.view_id)
        self.assertIsNone(request.source_id)
        self.assertEqual(request.target, RefreshTarget("p1"))


class RefreshCoordinatorTargetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def _recorder(self, coordinator):
        record = {"delivered": [], "failed": [], "statuses": [], "dispatched": []}
        coordinator.result_ready.connect(
            lambda request, _result: record["delivered"].append(
                (request.page_id, request.view_id)
            )
        )
        coordinator.failed.connect(
            lambda request, _message: record["failed"].append((request.page_id, request.view_id))
        )
        coordinator.status_changed.connect(
            lambda state, _backend: record["statuses"].append(state)
        )
        coordinator.dispatch_requested.connect(
            lambda request: record["dispatched"].append((request.view_id, request.quality))
        )
        return record

    def test_cancel_view_drops_an_in_flight_worker_and_keeps_another_view(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        record = self._recorder(coordinator)
        first = coordinator.make_request(
            "p1", RefreshCause.ANALYSIS, RenderQuality.EXACT, view_id="v1"
        )
        coordinator.submit_compute(first, lambda: (time.sleep(0.04) or ComputeResult(value=1)))
        preview, exact = coordinator.make_quality_pair(
            "p2", RefreshCause.ANALYSIS, view_id="v2"
        )
        coordinator.schedule_interactive(preview, exact)

        coordinator.cancel_view("v1")

        self.assertTrue(process_until(lambda: coordinator._running is None))
        self.assertEqual(record["delivered"], [])
        self.assertEqual(record["failed"], [])
        self.assertNotIn("complete", record["statuses"])
        # 另一视图的待派发槽位原样保留，仍然正常派发。
        self.assertIsNotNone(coordinator._pending_preview)
        self.assertIsNotNone(coordinator._pending_exact)
        coordinator.schedule_exact(exact, immediate=True)
        self.assertEqual(record["dispatched"], [("v2", RenderQuality.EXACT)])
        coordinator.shutdown()

    def test_cancel_view_clears_pending_slots_of_that_view_only(self):
        # 取消是同步发生的：短间隔不会让被取消的那一对先跑掉。
        coordinator = RefreshCoordinator(preview_interval_ms=20, exact_idle_ms=50)
        record = self._recorder(coordinator)
        first_preview, first_exact = coordinator.make_quality_pair(
            "p1", RefreshCause.TRANSFER_FUNCTION, view_id="v1"
        )
        coordinator.schedule_interactive(first_preview, first_exact)

        coordinator.cancel_view("v1")

        # 这个视图的预览 / 精确槽位都清掉，后续定时回调不会再派发它。
        self.assertIsNone(coordinator._pending_preview)
        self.assertIsNone(coordinator._pending_exact)
        self.assertFalse(coordinator.is_current(first_preview))
        coordinator._dispatch_preview()
        coordinator._dispatch_exact()
        self.assertEqual(record["dispatched"], [])
        # 另一视图照常排队与派发。
        second_preview, _second_exact = coordinator.make_quality_pair(
            "p2", RefreshCause.TRANSFER_FUNCTION, view_id="v2"
        )
        coordinator.schedule_preview(second_preview)
        self.assertTrue(process_until(lambda: bool(record["dispatched"]), timeout=6))
        self.assertEqual(record["dispatched"], [("v2", RenderQuality.PREVIEW)])
        coordinator.shutdown()

    def test_cancel_view_drops_a_queued_compute_but_not_the_running_other_view(self):
        coordinator = RefreshCoordinator()
        record = self._recorder(coordinator)
        other = coordinator.make_request(
            "p2", RefreshCause.ANALYSIS, RenderQuality.EXACT, view_id="v2"
        )
        coordinator.submit_compute(other, lambda: (time.sleep(0.04) or ComputeResult(value=1)))
        queued = coordinator.make_request(
            "p1", RefreshCause.ANALYSIS, RenderQuality.EXACT, view_id="v1"
        )
        coordinator.submit_compute(queued, lambda: ComputeResult(value=2))
        self.assertIsNotNone(coordinator._pending_compute)

        coordinator.cancel_view("v1")

        self.assertIsNone(coordinator._pending_compute)
        self.assertTrue(process_until(lambda: coordinator._running is None, timeout=6))
        self.assertEqual(record["delivered"], [("p2", "v2")])
        coordinator.shutdown()

    def test_cancel_view_silences_a_failing_worker(self):
        coordinator = RefreshCoordinator()
        record = self._recorder(coordinator)
        request = coordinator.make_request(
            "p1", RefreshCause.ANALYSIS, RenderQuality.EXACT, view_id="v1"
        )

        def boom():
            time.sleep(0.04)
            raise RuntimeError("计算失败")

        coordinator.submit_compute(request, boom)
        coordinator.cancel_view("v1")

        self.assertTrue(process_until(lambda: coordinator._running is None, timeout=6))
        self.assertEqual(record["failed"], [])
        self.assertEqual(record["delivered"], [])
        coordinator.shutdown()

    def test_cancel_view_does_not_touch_requests_without_a_view(self):
        coordinator = RefreshCoordinator()
        record = self._recorder(coordinator)
        request = coordinator.make_request("p1", RefreshCause.DENOISE, RenderQuality.EXACT)
        coordinator.submit_compute(request, lambda: ComputeResult(value=1))

        coordinator.cancel_view("v1")

        self.assertTrue(process_until(lambda: coordinator._running is None and record["delivered"], timeout=6))
        self.assertEqual(record["delivered"], [("p1", None)])
        coordinator.shutdown()

    def test_cancel_source_blocks_old_source_and_delivers_the_new_one(self):
        coordinator = RefreshCoordinator()
        record = self._recorder(coordinator)
        old = coordinator.make_request(
            "p1", RefreshCause.DATA_SOURCE, RenderQuality.EXACT, source_id="s1"
        )
        coordinator.submit_compute(old, lambda: (time.sleep(0.04) or ComputeResult(value=1)))

        coordinator.cancel_source("s1")

        self.assertTrue(process_until(lambda: coordinator._running is None, timeout=6))
        self.assertEqual(record["delivered"], [])
        self.assertNotIn("complete", record["statuses"])

        same_page = coordinator.make_request(
            "p1", RefreshCause.DATA_SOURCE, RenderQuality.EXACT, source_id="s2"
        )
        coordinator.submit_compute(same_page, lambda: ComputeResult(value=2))
        self.assertTrue(process_until(lambda: coordinator._running is None and len(record["delivered"]) == 1, timeout=6))
        new_page = coordinator.make_request(
            "p2", RefreshCause.DATA_SOURCE, RenderQuality.EXACT, source_id="s2"
        )
        coordinator.submit_compute(new_page, lambda: ComputeResult(value=3))
        self.assertTrue(process_until(lambda: coordinator._running is None and len(record["delivered"]) == 2, timeout=6))
        self.assertEqual(record["delivered"], [("p1", None), ("p2", None)])
        coordinator.shutdown()

    def test_cancelled_rotation_preview_is_not_presented_late(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        record = self._recorder(coordinator)
        first, _exact = coordinator.make_quality_pair(
            "p1", RefreshCause.ROTATION, view_id="v1"
        )
        coordinator.submit_compute(
            first, lambda: (time.sleep(0.04) or ComputeResult(value=1))
        )
        second, second_exact = coordinator.make_quality_pair(
            "p1", RefreshCause.ROTATION, view_id="v1"
        )
        coordinator.schedule_interactive(second, second_exact)

        coordinator.cancel_view("v1")

        self.assertTrue(process_until(lambda: coordinator._running is None, timeout=6))
        self.assertEqual(record["delivered"], [])
        coordinator.shutdown()

    def test_finish_sync_dispatch_settles_status_only_when_idle_and_current(self):
        coordinator = RefreshCoordinator(preview_interval_ms=10_000, exact_idle_ms=10_000)
        record = self._recorder(coordinator)
        req = coordinator.make_request(
            "p1", RefreshCause.DATA_SOURCE, RenderQuality.EXACT, view_id="v1"
        )
        coordinator.dispatch_requested.connect(
            lambda request: coordinator.finish_sync_dispatch(request, status="complete")
        )
        coordinator.schedule_exact(req, immediate=True)
        self.assertEqual(record["statuses"], ["computing", "complete"])

        # 存在待派发请求时不得提前收尾为 complete。
        record["statuses"].clear()
        first = coordinator.make_request(
            "p1", RefreshCause.ANALYSIS, RenderQuality.EXACT, view_id="v1"
        )
        pending = coordinator.make_request(
            "p1", RefreshCause.ANALYSIS, RenderQuality.PREVIEW, view_id="v1"
        )
        coordinator.schedule_preview(pending)
        self.assertFalse(coordinator.finish_sync_dispatch(first, status="complete"))
        self.assertNotIn("complete", record["statuses"])

        # 过期请求不得收尾状态。
        coordinator.cancel_view("v1")
        self.assertFalse(coordinator.finish_sync_dispatch(first, status="complete"))
        coordinator.shutdown()


if __name__ == "__main__":
    unittest.main()
