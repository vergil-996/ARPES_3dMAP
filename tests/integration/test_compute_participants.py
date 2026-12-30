"""Ordinary plugin delegation over core.compute and a managed contribution."""
from __future__ import annotations

import gc
import tempfile
import threading
import unittest
import weakref
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.data.compute_service import LocalComputeService
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.spectral_analysis.entry import SpectralAnalysisPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import (
    BandScopeError, ErrorCode, NotAuthorizedError, StalePluginInstanceError, TaskCancelledError,
)
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_COMPUTE, CORE_SHELL, CORE_WORKSPACE, EXT_SPECTRAL_ANALYSES
from bandscope.kernel.lifecycle import KernelRuntime


class _Client(BandScopePlugin):
    def __init__(self):
        self.validate_input = self.validate_output = lambda value: value

    def activate(self, ctx):
        self.ctx = ctx
        ctx.extensions.define_point(
            "lab.fit:models", version="1.0",
            input_validator=lambda x: self.validate_input(x),
            output_validator=lambda x: self.validate_output(x),
        )
        self.compute = ctx.get_service(CORE_COMPUTE)

    def submit(self, *, before_return=None, on_finished=None):
        method = self.ctx.extensions.resolve("lab.fit:models", "lab.models:line")

        def work(cancel, progress):
            result = method.invoke(3, cancel=cancel, progress=progress)
            if before_return:
                before_return()
            return result

        return self.compute.submit_task(
            work, inputs={}, params={"__involved_plugins__": (method,)},
            owner_plugin_id=self.ctx.plugin_id, data_generation=1, on_finished=on_finished,
        )


class _Model(BandScopePlugin):
    def __init__(self, factor):
        self.factor = factor
        self.calls = []
        self.on_call = None

    def activate(self, ctx):
        def run(value, *, cancel=None):
            self.calls.append(value)
            if self.on_call:
                self.on_call(cancel)
            return value * self.factor

        ctx.extensions.register(
            "lab.fit:models", "lab.models:line", run, version="1.0", accepts=">=1,<2",
        )


class ParticipantReloadTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.kernel = KernelRuntime(data_root=Path(tmp.name))
        self.compute = LocalComputeService(backend_mode="CPU", max_workers=1)
        self.addCleanup(self.compute.close)
        self.addCleanup(self.kernel.shutdown)
        self.kernel.services.register(
            CORE_COMPUTE, self.compute, version="2.0", owner_plugin_id="builtin.data", role="core_provider",
        )
        self.client = _Client()
        self.kernel.activate_plugin_object(self.client, plugin_id="lab.fit", version="1.0.0")
        self.algorithm = _Model(2)
        self.model = self.kernel.activate_plugin_object(self.algorithm, plugin_id="lab.models", version="1.0.0")

    def _block_validator(self, which):
        ready = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)

        def block(value):
            ready.set()
            release.wait(5)
            return value

        setattr(self.client, which, block)
        return ready, release

    def _check_validator_drain(self, which, expected_calls):
        # A direct extension call has no compute task hiding gaps in the
        # kernel's accounting of calls inside either validation function.
        ready, release = self._block_validator(which)
        method = self.client.ctx.extensions.resolve("lab.fit:models", "lab.models:line")
        catalog = self.kernel.extensions_catalog
        waiting = threading.Event()
        wait_for_exit = catalog.wait_for_owner_exit

        def observe_drain(*args, **kwargs):
            waiting.set()
            return wait_for_exit(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=2) as pool:
            result = pool.submit(method.invoke, 3)
            try:
                self.assertTrue(ready.wait(3))
                self.assertFalse(wait_for_exit("lab.fit", timeout=0))
                self.assertFalse(wait_for_exit("lab.models", timeout=0))
                with patch.object(catalog, "wait_for_owner_exit", side_effect=observe_drain):
                    reload = pool.submit(self.kernel.reload_plugin, "lab.models", plugin=_Model(5))
                    self.assertTrue(waiting.wait(3))
                    self.assertFalse(reload.done())
                    self.assertIs(self.kernel.active_instance("lab.models"), self.model)
            finally:
                release.set()
            with self.assertRaises(StalePluginInstanceError):
                result.result(timeout=3)
            self.assertTrue(reload.result(timeout=3).ok)
        self.assertEqual(self.algorithm.calls, expected_calls)
        self.assertTrue(wait_for_exit("lab.fit", timeout=0))
        self.assertTrue(wait_for_exit("lab.models", timeout=0))
        self.assertEqual(self.client.submit().result(timeout=3), 15)

    def test_reload_waits_for_input_validation_and_does_not_start_old_handler(self):
        self._check_validator_drain("validate_input", [])

    def test_reload_waits_for_output_validation_and_drops_old_output(self):
        self._check_validator_drain("validate_output", [3])

    def test_cancelled_while_validating_input_cannot_run_after_failed_reload_resumes_owner(self):
        ready, release = self._block_validator("validate_input")
        task = self.client.submit()
        self.assertTrue(ready.wait(3))
        busy = self.kernel.reload_plugin("lab.models", plugin=_Model(5), task_mode="cancel", drain_timeout=0)
        self.assertEqual(busy.code, ErrorCode.TASK_BUSY.value)
        self.assertTrue(task.cancel_token.cancelled)
        release.set()
        self.assertTrue(self.compute.wait_for_owner_exit("lab.models", timeout=3))
        self.compute.resume_owner("lab.models")
        with self.assertRaises(TaskCancelledError):
            task.result(timeout=0)
        self.assertEqual(self.algorithm.calls, [])
        self.assertEqual(self.client.submit().result(timeout=3), 6)

    def test_cancel_notifies_handler_before_waiting_for_its_invocation(self):
        ready = threading.Event()
        observed = threading.Event()

        def wait_for_cancellation(cancel):
            ready.set()
            if cancel.wait(5):
                observed.set()

        self.algorithm.on_call = wait_for_cancellation
        task = self.client.submit()
        self.assertTrue(ready.wait(3))
        reload = self.kernel.reload_plugin("lab.models", plugin=_Model(5), task_mode="cancel", drain_timeout=2)
        self.assertTrue(reload.ok, reload.message)
        self.assertTrue(observed.is_set())
        with self.assertRaises(TaskCancelledError):
            task.result(timeout=0)
        self.assertEqual(self.client.submit().result(timeout=3), 15)

    def test_nested_worker_and_callback_keep_external_origin_even_with_manual_handle(self):
        method = self.client.ctx.extensions.resolve("lab.fit:models", "lab.models:line")
        observations = []

        def attempt():
            visible = self.client.ctx.extensions.list("lab.fit:models")
            try:
                result = method.invoke(3)
            except NotAuthorizedError:
                result = "denied"
            observations.append((len(visible), result))

        with self.kernel.action_access.invocation("external", session_id="remote"):
            task = self.client.compute.submit_task(
                attempt, inputs={}, params={}, owner_plugin_id="lab.fit",
                data_generation=1, on_finished=attempt,
            )
        task.result(timeout=3)
        self.assertTrue(self.compute.wait_for_owner_exit("lab.fit", timeout=3))
        self.compute.resume_owner("lab.fit")
        self.assertEqual(observations, [(0, "denied"), (0, "denied")])
        self.assertEqual(self.algorithm.calls, [])
        self.assertEqual(self.client.submit().result(timeout=3), 6)

    def test_plugin_manager_sees_and_drains_algorithm_even_after_invoke_returned(self):
        ready = threading.Event()
        release = threading.Event()
        self.addCleanup(release.set)
        writes = []

        def block():
            ready.set()
            release.wait(5)

        def deliver(task):
            try:
                writes.append(task.result(timeout=0))
            except BandScopeError:
                pass

        task = self.client.submit(before_return=block, on_finished=deliver)
        self.assertTrue(ready.wait(3))
        preview = self.kernel.plugin_manager().preview_impact("lab.models", action="upgrade")
        self.assertTrue(preview["requires_confirmation"])
        self.assertEqual([item["task_id"] for item in preview["running_tasks"]], [task.task_id])
        busy = self.kernel.reload_plugin(
            "lab.models", plugin=_Model(5), task_mode="cancel", drain_timeout=0.05,
        )
        self.assertFalse(busy.ok)
        self.assertEqual(busy.code, ErrorCode.TASK_BUSY.value)
        self.assertIs(self.kernel.active_instance("lab.models"), self.model)
        with self.assertRaises(TaskCancelledError):
            task.result(timeout=0)
        release.set()
        upgraded = self.kernel.reload_plugin("lab.models", plugin=_Model(5))
        self.assertTrue(upgraded.ok, upgraded.message)
        self.assertEqual(writes, [])
        self.assertEqual(self.client.submit().result(timeout=3), 15)
        self.assertTrue(self.compute.wait_for_owner_exit("lab.models", timeout=3))
        self.compute.resume_owner("lab.models")
        self.assertFalse(self.kernel.plugin_manager().preview_impact("lab.models")["running_tasks"])

    def test_submitter_cannot_transfer_ownership_or_drain_another_plugin(self):
        calls = []
        proxy = self.client.compute
        self.assertEqual(proxy.active_backend(), "CPU")
        self.assertIsInstance(proxy.is_cuda_available(), bool)
        denied = proxy.submit_task(
            lambda: calls.append(1), inputs={}, params={},
            owner_plugin_id="lab.models", data_generation=1,
        )
        self.assertEqual(denied.code, ErrorCode.NOT_AUTHORIZED.value)
        self.assertEqual(proxy.wait_for_owner_exit("lab.models").code, ErrorCode.NOT_AUTHORIZED.value)
        self.assertEqual(self.client.submit().result(timeout=3), 6)
        self.assertEqual(calls, [])

    def test_only_matching_sourceless_page_snapshot_can_skip_source_lookup(self):
        self.compute.set_generation_checker(lambda generation: generation == 7)
        calls = []
        snapshot = DataSnapshot(
            DataScope.PAGE_RAW, DataKind.CURVE_1D, "", np.array([3., 2., 1.]),
            (AxisSpec("E", "Energy", "eV", np.arange(3), True, True),), 0, page_id="curve",
        )

        def submit(snap, page_id="curve", generation=0):
            params = {} if page_id is None else {"__sourceless_page_id__": page_id}

            def work(inputs, params, cancel, progress):
                calls.append(inputs["snapshot"].page_id)
                return float(inputs["snapshot"].array.sum())

            return self.client.compute.submit_task(
                work, inputs={"snapshot": snap}, params=params,
                owner_plugin_id="lab.fit", data_generation=generation,
            )

        for bad, page, generation in (
            (None, "curve", 0), ({"page_id": "curve"}, "curve", 0),
            (snapshot, "other", 0), (snapshot, "", 0), (snapshot, "curve", 7),
            (replace(snapshot, source_id="source"), "curve", 0),
            (replace(snapshot, data_generation=7), "curve", 0),
            (replace(snapshot, data_generation=False), "curve", 0),
            (replace(snapshot, scope=DataScope.SOURCE_RAW), "curve", 0),
        ):
            with self.subTest(snapshot=bad, page=page, generation=generation):
                with self.assertRaises(BandScopeError) as caught:
                    submit(bad, page, generation)
                self.assertIs(caught.exception.code, ErrorCode.INVALID_PARAMS)
        with self.assertRaises(BandScopeError) as caught:
            submit(snapshot, page_id=None).result(timeout=3)
        self.assertIs(caught.exception.code, ErrorCode.DATA_GENERATION_STALE)
        self.assertEqual(calls, [])
        standalone = submit(snapshot)
        self.assertEqual(standalone.result(timeout=3), 6)
        sourced = submit(replace(snapshot, source_id="s", data_generation=7), None, 7)
        self.assertEqual(sourced.result(timeout=3), 6)
        self.compute.invalidate_generation(7)
        with self.assertRaises(BandScopeError) as caught:
            sourced.result(timeout=0)
        self.assertIs(caught.exception.code, ErrorCode.DATA_GENERATION_STALE)
        self.assertEqual(standalone.result(timeout=0), 6)
        self.compute.invalidate_generation(0)
        with self.assertRaises(BandScopeError) as caught:
            standalone.result(timeout=0)
        self.assertIs(caught.exception.code, ErrorCode.DATA_GENERATION_STALE)
        self.assertEqual(calls, ["curve", "curve"])

    def test_old_result_cannot_be_delivered_to_replacement_with_identical_id(self):
        old = self.client.submit()
        self.assertEqual(old.result(timeout=3), 6)
        self.assertTrue(self.kernel.reload_plugin("lab.models", plugin=_Model(5)).ok)
        with self.assertRaises(StalePluginInstanceError):
            old.result(timeout=0)
        self.assertEqual(self.client.submit().result(timeout=3), 15)


class _SpectrumProbe(BandScopePlugin):
    def activate(self, ctx):
        self.refs = []
        self.workspace = ctx.get_service(CORE_WORKSPACE)
        self.shell = ctx.get_service(CORE_SHELL)

        def double(request):
            x = request.snapshot.axes[0].values.copy()
            y = request.snapshot.array * 2
            self.refs.extend(weakref.ref(obj) for obj in (request.snapshot, x, y))
            return {"x": x, "x_unit": "eV", "y": y, "y_unit": "counts"}

        ctx.extensions.register(
            EXT_SPECTRAL_ANALYSES, "lab_probe:double", double, entry="double", accepts=">=1,<2",
            metadata={"required_data_kinds": ["1d"], "result_kind": "curve"},
        )


class SpectralComputeLifetimeTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        kernel = KernelRuntime(data_root=Path(tmp.name), load_external_plugins=False)
        self.addCleanup(kernel.shutdown)
        kernel._register_kernel_services()
        self.probe = _SpectrumProbe()
        for pid, plugin in (
            ("builtin.shell", ShellPlugin()), ("builtin.data", DataComputePlugin(backend_mode="CPU")),
            ("builtin.workspace", WorkspacePlugin()), ("builtin.spectral_analysis", SpectralAnalysisPlugin()),
            ("lab_probe", self.probe),
        ):
            kernel.activate_plugin_object(plugin, plugin_id=pid, version="2.0.0")
        self.compute = kernel.services.lookup(CORE_COMPUTE)
        self.ws = self.probe.workspace
        page = self.ws.create_page("builtin:generic_curve", open_view=False, activate=False, params={
            "base_curve": {"x_data": [-2., -1., 0.], "x_unit": "eV", "x_axis_key": "E",
                           "y_data": [3., 2., 1.], "y_unit": "counts"},
        })
        self.assertTrue(page.ok, page)
        self.pid = page.page_id

    def command(self, name, **kwargs):
        reply = self.probe.shell.execute_command("builtin.spectral_analysis:" + name, **kwargs)
        self.assertTrue(reply.ok, reply)
        return reply.result

    def before_delivery(self):
        receipt = self.command("run_external_analysis", page_id=self.pid, analysis_id="lab_probe:double",
                               open_view=False, activate=False)
        self.assertTrue(receipt["ok"], receipt)
        # Test barrier only. The plugin uses the shell for every business call.
        try:
            self.assertTrue(self.compute.wait_for_owner_exit("lab_probe", timeout=3))
        finally:
            self.compute.resume_owner("lab_probe")
        return receipt["task_id"]

    def test_receipts_survive_after_raw_requests_and_outputs_are_collected(self):
        ids = [self.before_delivery() for _ in range(8)]
        self.assertEqual(len(set(ids)), 8)
        self.app.processEvents()
        gc.collect()
        self.assertEqual(len(self.probe.refs), 24)
        self.assertEqual(sum(ref() is not None for ref in self.probe.refs), 0)
        for key in ids:
            status = self.command("get_analysis_task", task_id=key)
            self.assertEqual(status["state"], "succeeded", status)
            page = self.ws.get_page(status["page_id"])
            self.assertEqual(page.parent_page_id, self.pid)
            self.assertIsNone(page.source_id)
            self.assertEqual(page.provenance["params"]["base_curve"]["y_data"], [6., 4., 2.])

    def test_sourceless_revision_change_still_blocks_queued_commit(self):
        key = self.before_delivery()
        changed = self.ws.update_page_params(self.pid, {"title": "revised"}, recompute=False)
        self.assertTrue(changed.ok, changed)
        self.app.processEvents()
        status = self.command("get_analysis_task", task_id=key)
        self.assertEqual(status["code"], ErrorCode.REVISION_CONFLICT.value, status)
        self.assertEqual([p.page_id for p in self.ws.list_pages()], [self.pid])
        gc.collect()
        self.assertEqual(sum(ref() is not None for ref in self.probe.refs), 0)
