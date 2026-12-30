"""Lifetime of inputs, workers, callbacks and results in a long-running CPU service."""
from __future__ import annotations

import gc
import threading
import unittest
import weakref
from unittest.mock import patch

import numpy as np

from bandscope.builtin.data import compute_service
from bandscope.contracts.compute import ResourceBudget, TaskState
from bandscope.contracts.errors import (
    BandScopeError,
    ErrorCode,
    ResourceLimitError,
    StalePluginInstanceError,
    TaskCancelledError,
    TaskTimeoutError,
)


class ComputeLifetimeTests(unittest.TestCase):
    def setUp(self):
        self.compute = compute_service.LocalComputeService(backend_mode="CPU", max_workers=1)
        self.addCleanup(self.compute.close)

    def submit(self, fn, owner="lab.fit", **kwargs):
        return self.compute.submit_task(
            fn, inputs=kwargs.pop("inputs", {}), params=kwargs.pop("params", {}),
            owner_plugin_id=owner, data_generation=7, **kwargs,
        )

    def block_worker(self, owner="lab.fit", **kwargs):
        started = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def work(cancel, progress):
            started.set()
            release.wait(5)
            progress(0.9, "late")
            return 9

        task = self.submit(work, owner, **kwargs)
        self.assertTrue(started.wait(3))
        return task, release

    def assert_collectible(self, refs):
        gc.collect()
        self.assertEqual(sum(ref() is not None for ref in refs), 0)

    def test_service_releases_all_eight_inputs_and_outputs_before_shutdown(self):
        refs = []
        for index in range(8):
            source = np.full(16384, index, dtype=np.float32)
            task = self.submit(lambda i, p, c, report: i["source"].copy(), inputs={"source": source})
            result = task.result(timeout=3)
            self.assertIsNot(source, result)
            self.assertIs(task.result(timeout=0), result)
            self.assertEqual(result[0], index)
            refs.extend((weakref.ref(source), weakref.ref(result)))
            del source, result, task
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=3))
        self.assert_collectible(refs)
        self.assertTrue(self.compute.health_check())

    def test_completed_handle_keeps_result_but_releases_inputs_and_callbacks(self):
        data = np.arange(16)
        extra = np.arange(8)
        worker = lambda i, p, c, report: i["source"].copy()
        callback = lambda task: task.state()
        refs = [weakref.ref(value) for value in (data, extra, worker, callback)]
        task = self.submit(worker, inputs={"source": data}, params={"other": extra}, on_finished=callback)
        del data, extra, worker, callback
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=3))
        self.assert_collectible(refs)
        np.testing.assert_array_equal(task.result(timeout=0), np.arange(16))
        self.compute.invalidate_generation(7)
        with self.assertRaises(BandScopeError) as caught:
            task.result(timeout=0)
        self.assertIs(caught.exception.code, ErrorCode.DATA_GENERATION_STALE)

    def test_failed_and_rejected_tasks_drop_payloads_and_preserve_errors(self):
        def fail(i, p, c, report):
            raise ValueError("bad fit")

        handles = []
        refs = []
        for fn, params in ((fail, {}), (fail, {"estimated_output_bytes": 2**40})):
            source = np.arange(32)
            refs.append(weakref.ref(source))
            handles.append(self.submit(fn, inputs={"source": source}, params=params))
            del source
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=3))
        self.assert_collectible(refs)
        with self.assertRaisesRegex(ValueError, "bad fit"):
            handles[0].result(timeout=0)
        with self.assertRaises(ResourceLimitError):
            handles[1].result(timeout=0)

    def test_chained_worker_error_does_not_keep_worker_or_callback_frames(self):
        source = np.arange(32)
        other = np.arange(64)
        refs = [weakref.ref(source), weakref.ref(other)]

        def fail(i, p, c, report):
            try:
                raise ValueError("bad input")
            except ValueError as exc:
                raise RuntimeError("bad fit") from exc

        def finished(task, *, captured=other):
            try:
                task.result(timeout=0)
            except RuntimeError:
                pass

        task = self.submit(fail, inputs={"source": source}, on_finished=finished)
        del source, other, finished
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=3))
        self.assert_collectible(refs)
        with self.assertRaisesRegex(RuntimeError, "bad fit"):
            task.result(timeout=0)

    def test_bad_budget_never_registers_a_task_or_runs_a_worker(self):
        calls = []
        for key in compute_service.OUTPUT_HINT_KEYS:
            for number in (-1, float("nan"), float("inf"), True):
                with self.subTest(key=key, number=number):
                    with self.assertRaises(BandScopeError) as caught:
                        self.submit(lambda: calls.append(1), params={key: number}, on_finished=calls.append)
                    self.assertIs(caught.exception.code, ErrorCode.INVALID_PARAMS)
        self.assertEqual(calls, [])
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=0.05))
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=0.05, cancel=True))
        rejected = self.submit(lambda: calls.append(1), "lab.other", params={"estimated_output_bytes": 2**40})
        self.assertIs(rejected.state(), TaskState.FAILED)
        self.assertTrue(self.compute.wait_for_owner_exit("lab.other", timeout=0.05))
        self.assertEqual(calls, [])

    def test_running_and_cancelled_preview_until_actual_worker_exit(self):
        callbacks = []
        task, release = self.block_worker(
            params={"__involved_plugins__": ["lab.model"]},
            on_finished=lambda h: callbacks.append((h.state(), h.cancel_token.cancelled)),
        )
        preview, = self.compute.active_tasks_for_owner("lab.model")
        self.assertEqual(preview["state"], "running")
        self.assertEqual(preview["task_id"], task.task_id)
        self.assertEqual(preview["involved_plugins"], ["lab.fit", "lab.model"])
        self.assertFalse(self.compute.wait_for_owner_exit("lab.model", timeout=0.02, cancel=True))
        self.assertEqual(self.compute.active_tasks_for_owner("lab.fit")[0]["state"], "cancelled")
        self.assertEqual(callbacks, [(TaskState.CANCELLED, True)])
        release.set()
        self.assertTrue(self.compute.wait_for_owner_exit("lab.model", timeout=3))
        self.assertEqual(self.compute.active_tasks_for_owner("lab.fit"), ())
        self.assertEqual(task.progress(), (0, ""))
        with self.assertRaises(TaskCancelledError):
            task.result(timeout=0)

    def test_drain_waits_for_cancel_callback_even_if_worker_has_exited(self):
        started = threading.Event()
        release_callback = threading.Event()

        def finished(task):
            started.set()
            release_callback.wait(5)

        task, release_worker = self.block_worker(on_finished=finished)
        thread = threading.Thread(target=task.cancel)
        thread.start()
        self.addCleanup(thread.join, 3)
        self.addCleanup(release_callback.set)
        self.assertTrue(started.wait(3))
        release_worker.set()
        # One worker: the unrelated task finishes only after the old one exits.
        self.assertEqual(self.submit(lambda: 3, "lab.other").result(timeout=3), 3)
        self.assertFalse(self.compute.wait_for_owner_exit("lab.fit", timeout=0))
        release_callback.set()
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=3))

    def test_queued_cancel_releases_inputs_without_waiting_for_unrelated_worker(self):
        _, release = self.block_worker("lab.other")
        data = np.arange(32)
        ref = weakref.ref(data)
        calls = []
        queued = self.submit(lambda: calls.append("ran"), inputs={"data": data}, on_finished=calls.append)
        del data
        queued.cancel()
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=0.1))
        self.assert_collectible([ref])
        self.assertEqual(calls, [queued])
        release.set()
        self.assertTrue(self.compute.wait_for_owner_exit("lab.other", timeout=3))
        self.assertEqual(calls, [queued])

    def test_close_drains_queued_work_but_still_waits_for_running_function(self):
        _, release = self.block_worker("lab.other")
        queued = self.submit(lambda: 10)
        self.compute.close()
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=0.1))
        self.assertFalse(self.compute.wait_for_owner_exit("lab.other", timeout=0))
        with self.assertRaises(StalePluginInstanceError):
            queued.result(timeout=0)
        release.set()
        self.assertTrue(self.compute.wait_for_owner_exit("lab.other", timeout=3))

    def test_sealing_a_participant_rejects_new_tasks_and_discards_late_results(self):
        params = {"__involved_plugins__": ("lab.model",)}
        task, release = self.block_worker(params=params)
        self.compute.seal_owner("lab.model")
        self.assertTrue(task.cancel_token.cancelled)
        with self.assertRaises(StalePluginInstanceError):
            self.submit(lambda: 1, params=params)
        self.compute.unseal_owner("lab.model")
        release.set()
        with self.assertRaises(StalePluginInstanceError):
            task.result(timeout=3)
        self.assertEqual(self.submit(lambda: 2, params=params).result(timeout=3), 2)

    def test_recheck_participant_if_reload_or_pause_occurs_during_preflight(self):
        params = {"__involved_plugins__": ("lab.model",)}
        calls = []

        def replace(*args):
            self.assertEqual(self.compute.active_tasks_for_owner("lab.model"), ())
            self.compute.seal_owner("lab.model")
            self.compute.unseal_owner("lab.model")

        def pause(*args):
            self.assertTrue(self.compute.wait_for_owner_exit("lab.model", timeout=0))

        with patch.object(compute_service, "check_inputs_budget", side_effect=replace):
            with self.assertRaises(StalePluginInstanceError):
                self.submit(lambda: calls.append(1), params=params)
        with patch.object(compute_service, "check_inputs_budget", side_effect=pause):
            with self.assertRaises(BandScopeError) as caught:
                self.submit(lambda: calls.append(1), params=params)
            self.assertIs(caught.exception.code, ErrorCode.TASK_BUSY)
        self.compute.resume_owner("lab.model")
        fresh = self.submit(lambda: 3, params=params)
        self.assertEqual(fresh.result(timeout=3), 3)
        self.compute.seal_owner("lab.model")
        self.compute.unseal_owner("lab.model")
        with self.assertRaises(StalePluginInstanceError):
            fresh.result(timeout=0)
        self.assertEqual(calls, [])

    def test_malformed_participants_cannot_silently_bypass_tracking(self):
        for items in ("lab.model", ("",), (object(),)):
            with self.subTest(items=items), self.assertRaises(BandScopeError) as caught:
                self.submit(lambda: 0, params={"__involved_plugins__": items})
            self.assertIs(caught.exception.code, ErrorCode.INVALID_PARAMS)
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=0))

    def test_executor_submission_failure_releases_payload_and_drains(self):
        data = np.arange(8)
        ref = weakref.ref(data)
        calls = []
        with patch.object(self.compute._executor, "submit", side_effect=RuntimeError("cannot start")):
            task = self.submit(lambda: 0, inputs={"data": data}, on_finished=calls.append)
        del data
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=0))
        with self.assertRaises(StalePluginInstanceError):
            task.result(timeout=0)
        self.assertEqual(calls, [task])
        self.assert_collectible([ref])

    def test_cancelled_token_or_expired_deadline_cannot_publish_success(self):
        def cancelled(cancel):
            cancel.cancel()
            return 1

        with self.assertRaises(TaskCancelledError):
            self.submit(cancelled).result(timeout=3)
        now = [1.0]
        with patch.object(self.compute, "_clock", side_effect=lambda: now[0]):
            def too_late():
                now[0] += 5
                return 2

            with self.assertRaises(TaskTimeoutError):
                self.submit(too_late, timeout=1).result(timeout=3)

    def test_output_validation_exception_finishes_and_drains_task(self):
        calls = []
        with patch.object(compute_service, "validate_output_budget", side_effect=ValueError("bad output")):
            task = self.submit(lambda: 0, on_finished=calls.append)
            self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=3))
        self.assertIs(task.state(), TaskState.FAILED)
        with self.assertRaisesRegex(ValueError, "bad output"):
            task.result(timeout=0)
        self.assertEqual(calls, [task])

    def test_budget_counts_distinct_arrays_in_inputs_and_params(self):
        with self.assertRaises(ResourceLimitError):
            compute_service.check_inputs_budget(
                {"x": np.arange(8, dtype=np.uint8)}, {"y": np.arange(8, dtype=np.uint8)},
                ResourceBudget(max_bytes=12),
            )
