"""R4 compute scheduler tests: budgets, cancellation, timeout, stale generations."""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np

from bandscope.builtin.data.compute_service import LocalComputeService
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.contracts.compute import ResourceBudget, TaskState
from bandscope.contracts.data import (
    AxisSpec,
    Curve,
    DataKind,
    DataSnapshot,
    Map2D,
)
from bandscope.contracts.errors import (
    BandScopeError,
    ErrorCode,
    ResourceLimitError,
    StalePluginInstanceError,
    TaskCancelledError,
    TaskTimeoutError,
)
from bandscope.contracts.services import CORE_COMPUTE, CORE_DATA
from tests.builtin import test_data_compute_support as support
from tests.support.plugin2_harness import HarnessKernel

OWNER = "test.plugin"


def axis(role):
    return AxisSpec(
        role=role,
        label=role,
        unit="",
        values=np.array([0.0, 1.0], dtype=np.float64),
        is_monotonic=True,
        is_uniform=True,
    )


class _ComputeCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory(prefix="bandscope-r4-compute-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self.harness = HarnessKernel(data_root=self.root / "harness")
        self.addCleanup(self.harness.shutdown)
        self.plugin = DataComputePlugin(derived_root=self.root / "derived")
        self.instance = self.harness.activate(self.plugin, plugin_id="builtin.data", version="2.0.0")
        self.data = self.harness.service(CORE_DATA)
        self.compute = self.harness.service(CORE_COMPUTE)
        support.write_4d_npz(self.root / "scan.npz")
        receipt = self.data.load_source(self.root / "scan.npz")
        self.assertTrue(receipt.ok, receipt.message)
        self.generation = next(
            record.data_generation
            for record in self.data.list_sources()
            if record.source_id == receipt.source_id
        )

    def submit(self, fn, **kwargs):
        params = {
            "inputs": {},
            "params": {},
            "title": "task",
            "owner_plugin_id": OWNER,
            "data_generation": self.generation,
            "timeout": 5.0,
        }
        params.update(kwargs)
        return self.compute.submit_task(fn, **params)


class ComputeBasicTests(_ComputeCase):
    def test_success_progress_callback_and_arguments(self):
        calls = []

        def fn(inputs, params, cancel, progress):
            self.assertEqual(params["scale"], 2.0)
            progress(0.5, "half")
            value = float(np.sum(inputs["data"], dtype=np.float32)) * params["scale"]
            progress(1.0, "done")
            return value

        data = np.arange(12, dtype=np.float32).reshape(3, 4)
        handle = self.submit(
            fn,
            inputs={"data": data},
            params={"scale": 2.0},
            title="sum",
            on_finished=calls.append,
        )
        self.assertTrue(handle.wait(5.0))
        self.assertTrue(handle.done())
        self.assertIs(handle.state(), TaskState.SUCCEEDED)
        self.assertTrue(handle.task_id.startswith("compute-"))
        self.assertEqual(handle.result(timeout=1.0), float(np.sum(data, dtype=np.float32)) * 2.0)
        self.assertEqual(handle.progress(), (1.0, "done"))
        self.assertEqual(calls, [handle])
        snapshot = handle.snapshot()
        self.assertEqual(snapshot["state"], "succeeded")
        self.assertEqual(snapshot["owner_plugin_id"], OWNER)
        self.assertEqual(snapshot["data_generation"], self.generation)
        self.assertEqual(snapshot["error_code"], "")

    def test_keyword_only_worker_and_zero_argument_callback(self):
        calls = []

        def fn(*, inputs, params, cancel, progress):
            progress(0.5, "kw")
            return params["value"] + 1

        handle = self.submit(fn, params={"value": 4}, on_finished=lambda: calls.append("done"))
        self.assertEqual(handle.result(timeout=5.0), 5)
        self.assertEqual(calls, ["done"])

    def test_two_argument_worker_shape_is_supported(self):
        def fn(cancel, progress):
            progress(0.25, "step")
            cancel.raise_if_cancelled()
            return 42

        handle = self.submit(fn)
        self.assertEqual(handle.result(timeout=5.0), 42)
        self.assertIs(handle.state(), TaskState.SUCCEEDED)

    def test_required_keywords_types_and_callback_failures(self):
        with self.assertRaises(TypeError):
            self.compute.submit_task(
                lambda inputs, params, cancel, progress: 1, inputs={}, params={}
            )
        with self.assertRaises(TypeError):
            self.compute.submit_task(
                lambda inputs, params, cancel, progress: 1,
                inputs={},
                params={},
                owner_plugin_id=OWNER,
            )
        bad_calls = [
            {"inputs": {}, "params": {}, "owner_plugin_id": "", "data_generation": 1},
            {"inputs": {}, "params": {}, "owner_plugin_id": OWNER, "data_generation": "1"},
            {"inputs": {}, "params": {}, "owner_plugin_id": OWNER, "data_generation": 1, "timeout": -1},
            {"inputs": {}, "params": {}, "owner_plugin_id": OWNER, "data_generation": 1, "timeout": float("nan")},
            {"inputs": [], "params": {}, "owner_plugin_id": OWNER, "data_generation": 1},
            {"inputs": {}, "params": [], "owner_plugin_id": OWNER, "data_generation": 1},
        ]
        for kwargs in bad_calls:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(BandScopeError) as ctx:
                    self.compute.submit_task(
                        lambda inputs, params, cancel, progress: 1, **kwargs
                    )
                self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)
        with self.assertRaises(TypeError):
            self.compute.submit_task(123, inputs={}, params={}, owner_plugin_id=OWNER, data_generation=1)

        def raising_callback(handle):
            raise RuntimeError("callback boom")

        handle = self.submit(
            lambda inputs, params, cancel, progress: 7, on_finished=raising_callback
        )
        self.assertEqual(handle.result(timeout=5.0), 7)
        self.assertIs(handle.state(), TaskState.SUCCEEDED)
        self.assertTrue(self.compute.health_check())


class ComputeBudgetTests(_ComputeCase):
    def test_oversized_input_bytes_rejected_before_materialising(self):
        called = []
        huge = np.broadcast_to(np.zeros(1, dtype=np.float32), (1024, 1024, 129))
        self.assertGreater(int(huge.nbytes), 512 * 1024 * 1024)
        calls = []

        def fn(inputs, params, cancel, progress):
            called.append(True)
            return 1

        handle = self.submit(fn, inputs={"data": huge}, on_finished=calls.append)
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")
        self.assertEqual(called, [])
        self.assertEqual(calls, [handle])
        with self.assertRaises(ResourceLimitError) as ctx:
            handle.result(timeout=1.0)
        self.assertEqual(ctx.exception.code.value, "resource_limit")
        self.assertIn("bytes", ctx.exception.details)

        hint = self.submit(
            fn, params={"estimated_output_bytes": 600 * 1024 * 1024}
        )
        self.assertIs(hint.state(), TaskState.FAILED)
        self.assertEqual(hint.error_code, "resource_limit")
        self.assertEqual(called, [])

    def test_curve_points_curves_group_and_map_cells_limits(self):
        too_many_points = Curve(
            x=np.zeros(200_001, dtype=np.float64),
            y=np.zeros(200_001, dtype=np.float64),
        )
        handle = self.submit(lambda i, p, c, pr: 1, inputs={"curve": too_many_points})
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")
        exact_points = Curve(
            x=np.zeros(200_000, dtype=np.float64),
            y=np.zeros(200_000, dtype=np.float64),
        )
        accepted = self.submit(lambda i, p, c, pr: 1, inputs={"curve": exact_points})
        self.assertEqual(accepted.result(timeout=5.0), 1)

        small = lambda: Curve(x=np.zeros(2), y=np.zeros(2))
        thirteen = [small() for _ in range(13)]
        handle = self.submit(lambda i, p, c, pr: 1, inputs={"curves": thirteen})
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")
        twelve = [small() for _ in range(12)]
        accepted = self.submit(lambda i, p, c, pr: 1, inputs={"curves": twelve})
        self.assertEqual(accepted.result(timeout=5.0), 1)

        big_map = Map2D(
            array=np.broadcast_to(np.zeros(1, dtype=np.float32), (2001, 2000)),
            x=axis("X"),
            y=axis("Y"),
        )
        handle = self.submit(lambda i, p, c, pr: 1, inputs={"map": big_map})
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")

        snapshot = DataSnapshot(
            scope="source_raw",
            kind=DataKind.CURVE_1D,
            source_id="s",
            array=np.zeros(200_001, dtype=np.float32),
            axes=(),
            data_generation=1,
        )
        handle = self.submit(lambda i, p, c, pr: 1, inputs={"snap": snapshot})
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")

    def test_output_is_validated_after_completion(self):
        def returns_big_map(inputs, params, cancel, progress):
            return Map2D(
                array=np.broadcast_to(np.zeros(1, dtype=np.float32), (2001, 2000)),
                x=axis("X"),
                y=axis("Y"),
            )

        handle = self.submit(returns_big_map)
        self.assertTrue(handle.wait(5.0))
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")
        with self.assertRaises(ResourceLimitError):
            handle.result(timeout=1.0)

        def returns_big_array(inputs, params, cancel, progress):
            return {"data": np.broadcast_to(np.zeros(1, dtype=np.float32), (1024, 1024, 129))}

        handle = self.submit(returns_big_array)
        self.assertTrue(handle.wait(5.0))
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")
        with self.assertRaises(ResourceLimitError):
            handle.result(timeout=1.0)

    def test_worker_exceptions_map_to_stable_error_codes(self):
        def value_error(inputs, params, cancel, progress):
            raise ValueError("bad params")

        handle = self.submit(value_error)
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "invalid_params")
        with self.assertRaises(ValueError):
            handle.result(timeout=1.0)

        def runtime_error(inputs, params, cancel, progress):
            raise RuntimeError("unexpected")

        handle = self.submit(runtime_error)
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "output_validation_failed")
        with self.assertRaises(RuntimeError):
            handle.result(timeout=1.0)

        def contract_error(inputs, params, cancel, progress):
            raise BandScopeError(ErrorCode.INVALID_PARAMS, "explicit")

        handle = self.submit(contract_error)
        self.assertTrue(handle.wait(3.0))
        self.assertEqual(handle.error_code, "invalid_params")
        with self.assertRaises(BandScopeError) as ctx:
            handle.result(timeout=1.0)
        self.assertIs(ctx.exception.code, ErrorCode.INVALID_PARAMS)

        def cancelled_inside(inputs, params, cancel, progress):
            cancel.cancel()
            cancel.raise_if_cancelled()

        handle = self.submit(cancelled_inside)
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.CANCELLED)
        self.assertEqual(handle.error_code, "cancelled")
        with self.assertRaises(TaskCancelledError) as ctx:
            handle.result(timeout=1.0)
        self.assertEqual(ctx.exception.code.value, "cancelled")


class ComputeCancellationTests(_ComputeCase):
    def test_cooperative_cancel_and_late_result_discard(self):
        started = threading.Event()
        finished = threading.Event()
        calls = []

        def fn(inputs, params, cancel, progress):
            started.set()
            for _ in range(300):
                cancel.raise_if_cancelled()
                time.sleep(0.01)
            finished.set()
            return "late"

        handle = self.submit(fn, timeout=10.0, on_finished=calls.append)
        self.assertTrue(started.wait(3.0))
        handle.cancel()
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.CANCELLED)
        self.assertEqual(handle.error_code, "cancelled")
        self.assertEqual(calls, [handle])
        with self.assertRaises(TaskCancelledError) as ctx:
            handle.result(timeout=1.0)
        self.assertEqual(ctx.exception.code.value, "cancelled")
        handle.cancel()
        self.assertEqual(calls, [handle])

    def test_worker_ignoring_cancel_discards_late_result_and_progress(self):
        started = threading.Event()
        calls = []
        release = threading.Event()

        def fn(inputs, params, cancel, progress):
            started.set()
            release.wait(3.0)
            progress(0.9, "too late")
            return "late"

        handle = self.submit(fn, timeout=10.0, on_finished=calls.append)
        self.assertTrue(started.wait(3.0))
        handle.cancel()
        self.assertTrue(handle.wait(3.0))
        release.set()
        time.sleep(0.15)
        self.assertIs(handle.state(), TaskState.CANCELLED)
        self.assertEqual(handle.error_code, "cancelled")
        self.assertEqual(handle.progress_fraction, 0.0)
        self.assertEqual(calls, [handle])
        with self.assertRaises(TaskCancelledError):
            handle.result(timeout=1.0)

    def test_timeout_marks_task_and_discards_late_result(self):
        started = threading.Event()
        release = threading.Event()
        calls = []

        def fn(inputs, params, cancel, progress):
            started.set()
            release.wait(3.0)
            return "late"

        handle = self.submit(fn, timeout=0.05, on_finished=calls.append)
        self.assertTrue(started.wait(3.0))
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.TIMEOUT)
        self.assertEqual(handle.error_code, "timeout")
        with self.assertRaises(TaskTimeoutError) as ctx:
            handle.result(timeout=1.0)
        self.assertEqual(ctx.exception.code.value, "timeout")
        release.set()
        time.sleep(0.15)
        self.assertIs(handle.state(), TaskState.TIMEOUT)
        self.assertEqual(calls, [handle])
        with self.assertRaises(TaskTimeoutError):
            handle.result(timeout=1.0)

    def test_waiting_for_result_times_out_without_marking_task(self):
        release = threading.Event()
        handle = self.submit(
            lambda inputs, params, cancel, progress: (release.wait(3.0), 5)[1],
            timeout=5.0,
        )
        with self.assertRaises(TaskTimeoutError):
            handle.result(timeout=0.01)
        release.set()
        self.assertEqual(handle.result(timeout=3.0), 5)


class ComputeGenerationAndOwnerTests(_ComputeCase):
    def test_invalidate_generation_discards_running_task_and_rejects_new(self):
        started = threading.Event()
        release = threading.Event()

        def fn(inputs, params, cancel, progress):
            started.set()
            release.wait(3.0)
            return "late"

        handle = self.submit(fn, timeout=10.0)
        self.assertTrue(started.wait(3.0))
        self.compute.invalidate_generation(self.generation)
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.CANCELLED)
        self.assertEqual(handle.error_code, "data_generation_stale")
        with self.assertRaises(BandScopeError) as ctx:
            handle.result(timeout=1.0)
        self.assertIs(ctx.exception.code, ErrorCode.DATA_GENERATION_STALE)
        release.set()
        time.sleep(0.1)
        self.assertIs(handle.state(), TaskState.CANCELLED)

        rejected = self.submit(lambda i, p, c, pr: 1)
        self.assertIs(rejected.state(), TaskState.CANCELLED)
        self.assertEqual(rejected.error_code, "data_generation_stale")
        with self.assertRaises(BandScopeError):
            rejected.result(timeout=1.0)

    def test_data_generation_change_cancels_tasks_through_data_service(self):
        started = threading.Event()
        release = threading.Event()

        def fn(inputs, params, cancel, progress):
            started.set()
            release.wait(3.0)
            return "late"

        handle = self.submit(fn, timeout=10.0)
        self.assertTrue(started.wait(3.0))
        layout = {
            "array_key": "sample",
            "original_shape": [4, 3, 5, 3],
            "axis_roles": {"X": 0, "Y": 1, "E": 2, "T": 3},
            "role_order": ["X", "Y", "E", "T"],
            "coord_keys": {"X": "kx", "Y": "ky", "E": "E", "T": "time"},
            "coord_units": {"X": "Å⁻¹", "Y": "Å⁻¹", "E": "eV", "delay": "fs"},
            "scan_type": "time",
            "scan_name": "Delay",
        }
        source_id = self.data.list_sources()[0].source_id
        self.assertTrue(self.data.reassign_axes(source_id, layout).ok)
        self.assertTrue(handle.wait(3.0))
        self.assertEqual(handle.error_code, "data_generation_stale")
        release.set()
        time.sleep(0.1)
        with self.assertRaises(BandScopeError) as ctx:
            handle.result(timeout=1.0)
        self.assertIs(ctx.exception.code, ErrorCode.DATA_GENERATION_STALE)

    def test_seal_owner_and_service_close_discard_tasks(self):
        service = LocalComputeService(max_workers=2)
        self.addCleanup(service.close)
        started = threading.Event()
        release = threading.Event()

        def fn(inputs, params, cancel, progress):
            started.set()
            release.wait(3.0)
            return "late"

        handle = service.submit_task(
            fn,
            inputs={},
            params={},
            owner_plugin_id="ext.plugin",
            data_generation=1,
            timeout=10.0,
        )
        self.assertTrue(started.wait(3.0))
        service.seal_owner("ext.plugin")
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.CANCELLED)
        self.assertEqual(handle.error_code, "stale_instance")
        with self.assertRaises(StalePluginInstanceError):
            handle.result(timeout=1.0)
        with self.assertRaises(StalePluginInstanceError):
            service.submit_task(
                lambda i, p, c, pr: 1,
                inputs={},
                params={},
                owner_plugin_id="ext.plugin",
                data_generation=1,
            )
        other = service.submit_task(
            lambda i, p, c, pr: 9,
            inputs={},
            params={},
            owner_plugin_id="other.plugin",
            data_generation=1,
        )
        self.assertEqual(other.result(timeout=3.0), 9)
        release.set()
        time.sleep(0.05)

        started2 = threading.Event()
        release2 = threading.Event()

        def fn2(inputs, params, cancel, progress):
            started2.set()
            release2.wait(3.0)
            return "late"

        handle2 = service.submit_task(
            fn2,
            inputs={},
            params={},
            owner_plugin_id="other.plugin",
            data_generation=1,
            timeout=10.0,
        )
        self.assertTrue(started2.wait(3.0))
        service.close()
        self.assertTrue(handle2.wait(3.0))
        self.assertIs(handle2.state(), TaskState.CANCELLED)
        self.assertEqual(handle2.error_code, "stale_instance")
        release2.set()
        self.assertFalse(service.health_check())
        with self.assertRaises(StalePluginInstanceError):
            service.submit_task(
                lambda i, p, c, pr: 1,
                inputs={},
                params={},
                owner_plugin_id="other.plugin",
                data_generation=1,
            )
        with self.assertRaises(StalePluginInstanceError):
            service.execute_job("preview_downsample", {"data": np.ones((2, 2, 2), dtype=np.float32)})

    def test_plugin_deactivation_cancels_running_tasks(self):
        started = threading.Event()
        release = threading.Event()

        def fn(inputs, params, cancel, progress):
            started.set()
            release.wait(3.0)
            return "late"

        handle = self.submit(fn, timeout=10.0)
        self.assertTrue(started.wait(3.0))
        self.instance.deactivate()
        self.assertTrue(handle.wait(3.0))
        self.assertIs(handle.state(), TaskState.CANCELLED)
        self.assertEqual(handle.error_code, "stale_instance")
        with self.assertRaises(StalePluginInstanceError):
            handle.result(timeout=1.0)
        release.set()
        time.sleep(0.1)
        self.assertIs(handle.state(), TaskState.CANCELLED)
        self.assertFalse(self.compute.health_check())
        self.assertFalse(self.data.health_check())


class ComputeBackendScheduleTests(_ComputeCase):
    def test_backend_queries_mode_and_health(self):
        self.assertIsInstance(self.compute.is_cuda_available(), bool)
        self.assertIn(self.compute.active_backend(), ("CPU", "NVIDIA GPU"))
        self.assertTrue(self.compute.health_check())
        self.assertTrue(self.data.health_check())
        self.assertEqual(self.compute.set_backend_mode("CPU"), "CPU")
        self.assertEqual(self.compute.active_backend(), "CPU")
        self.assertEqual(self.compute.backend_mode(), "CPU")
        if not self.compute.is_cuda_available():
            self.assertEqual(self.compute.set_backend_mode("NVIDIA GPU"), "CPU")
            self.assertEqual(self.compute.active_backend(), "CPU")
        # Unknown modes fall back to Auto (BackendManager's established behaviour).
        self.assertEqual(self.compute.set_backend_mode("bogus"), "Auto")
        self.assertEqual(
            self.compute.active_backend(),
            "NVIDIA GPU" if self.compute.is_cuda_available() else "CPU",
        )
        self.assertEqual(self.compute.set_backend_mode("CPU"), "CPU")
        result = self.compute.execute_job(
            "preview_downsample", {"data": np.ones((4, 4, 4), dtype=np.float32)}
        )
        self.assertEqual(result.backend, "CPU")
        self.assertEqual(result.value.shape, (4, 4, 4))

    def test_heavy_tasks_respect_concurrency_limit(self):
        service = LocalComputeService(max_workers=4, max_heavy=1)
        self.addCleanup(service.close)
        lock = threading.Lock()
        state = {"active": 0, "peak": 0}

        def fn(inputs, params, cancel, progress):
            with lock:
                state["active"] += 1
                state["peak"] = max(state["peak"], state["active"])
            time.sleep(0.08)
            with lock:
                state["active"] -= 1
            return 1

        handles = [
            service.submit_task(
                fn,
                inputs={},
                params={},
                owner_plugin_id="heavy.plugin",
                data_generation=1,
                timeout=5.0,
                heavy=True,
            )
            for _ in range(2)
        ]
        for handle in handles:
            self.assertEqual(handle.result(timeout=5.0), 1)
        self.assertEqual(state["peak"], 1)

    def test_custom_resource_budget_is_used(self):
        service = LocalComputeService(budget=ResourceBudget(max_bytes=64, max_curve_points=4))
        self.addCleanup(service.close)
        self.assertEqual(service.budget.max_bytes, 64)
        self.assertEqual(service.budget.max_curve_points, 4)
        handle = service.submit_task(
            lambda i, p, c, pr: 1,
            inputs={"data": np.zeros(32, dtype=np.float32)},
            params={},
            owner_plugin_id=OWNER,
            data_generation=1,
        )
        self.assertIs(handle.state(), TaskState.FAILED)
        self.assertEqual(handle.error_code, "resource_limit")
        accepted = service.submit_task(
            lambda i, p, c, pr: 1,
            inputs={"curve": Curve(x=np.zeros(4, dtype=np.float32), y=np.zeros(4, dtype=np.float32))},
            params={},
            owner_plugin_id=OWNER,
            data_generation=1,
        )
        self.assertEqual(accepted.result(timeout=3.0), 1)


if __name__ == "__main__":
    unittest.main()
