"""2B — 独立作者提交能谱任务后，原目标与算法实例的写回边界。"""
from __future__ import annotations

import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.spectral_analysis.entry import SpectralAnalysisPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_AGENT, CORE_COMPUTE, CORE_SHELL, CORE_WORKSPACE,
    EVENT_WORKSPACE_PAGE_CREATED, EXT_SPECTRAL_ANALYSES,
)
from bandscope.kernel.lifecycle import KernelRuntime


class _DelayedSpectrum(BandScopePlugin):
    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()
        self.returned = threading.Event()

    def activate(self, ctx):
        def analyze(request):
            # 故意不响应取消，保证迟到的是一个可以正常建页的有效结果。
            x = next(axis.values for axis in request.snapshot.axes if axis.role.lower() == "e")
            y = request.snapshot.array.mean(axis=(0, 1))
            self.started.set()
            if not self.release.wait(10):
                raise TimeoutError("测试未释放算法")
            self.returned.set()
            return {"result_kind": "curve", "x": x, "y": y,
                    "x_label": "E", "x_unit": "eV", "y_label": "Mean", "y_unit": "counts"}

        ctx.extensions.register(
            EXT_SPECTRAL_ANALYSES, "lab_delay:mean", analyze, version="1.0",
            accepts=">=1,<2", entry="mean", display_name="延迟平均能谱",
            metadata={"required_data_kinds": ["3d"], "required_axes": ["e"],
                      "requires_selection": True, "result_kind": "curve"},
        )


class _Author(BandScopePlugin):
    def activate(self, ctx):
        self.shell = ctx.get_service(CORE_SHELL)
        self.workspace = ctx.get_service(CORE_WORKSPACE)
        self.crop = ctx.get_service("builtin.crop_selection.service")
        self.agent = ctx.get_service(CORE_AGENT, required=False)
        self.created = []
        ctx.subscribe(EVENT_WORKSPACE_PAGE_CREATED, self.created.append)


class SpectralLateResultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.kernel = KernelRuntime(data_root=self.root / "kernel", load_external_plugins=False)
        self.addCleanup(self.kernel.shutdown)
        self.kernel._register_kernel_services()
        for name, provider in (
            ("shell", ShellPlugin), ("data", DataComputePlugin), ("canvas", CanvasPlugin),
            ("workspace", WorkspacePlugin), ("display_controls", DisplayControlsPlugin),
            ("crop_selection", CropSelectionPlugin), ("spectral_analysis", SpectralAnalysisPlugin),
        ):
            self.kernel.activate_plugin_object(provider(), plugin_id="builtin." + name, version="2.0.0")
        self.algorithm = _DelayedSpectrum()
        self.addCleanup(self.algorithm.release.set)
        self.kernel.activate_plugin_object(self.algorithm, plugin_id="lab_delay", version="1.0.0")
        self.author = _Author()
        self.kernel.activate_plugin_object(self.author, plugin_id="lab_author", version="1.0.0")
        self.assertIsNone(self.author.agent)
        self.ws = self.author.workspace
        self.a = self._home("A", 6, active=True)
        self.b = self._home("B", 99, active=False)
        self.box = self.author.crop.commit_selection_update(
            self.a.page_id, op="add", bounds=[-0.5, 0.5, -1., 1., -2., -1.],
        )
        self.assertTrue(self.box["ok"], self.box)
        self.author.created.clear()

    def _command(self, name, **kwargs):
        receipt = self.author.shell.execute_command(name, **kwargs)
        self.assertTrue(receipt.ok, receipt)
        return receipt.result

    def _home(self, name, value, *, active):
        path = self.root / (name + ".npz")
        np.savez(path, data=np.full((5, 6, 7), value, dtype=np.float32),
                 kx=np.linspace(-1, 1, 5), ky=np.linspace(-2, 2, 6), energy=np.linspace(-3, 0, 7))
        source = self._command("builtin.data.load_source", path=str(path), activate=active, auto_open=False)
        self.assertTrue(source.ok, source)
        home = self.ws.create_page("builtin:home", source_id=source.source_id,
                                   open_view=active, activate=active)
        self.assertTrue(home.ok, home)
        return home

    def _start(self):
        submitted = self._command(
            "builtin.spectral_analysis:run_external_analysis",
            analysis_id="lab_delay:mean", page_id=self.a.page_id, params={}, open_view=False, activate=False,
        )
        self.assertTrue(submitted["ok"], submitted)
        self.assertTrue(submitted["task_id"], submitted)
        self.task_id = submitted["task_id"]
        self.assertTrue(self.algorithm.started.wait(3), submitted)
        self.assertFalse(self.author.created)

    def _finish_worker(self):
        # 宿主侧屏障。即便任务已报取消，也要等真实线程和完成回调退出。期间不派发 Qt 事件。
        compute = self.kernel.services.lookup(CORE_COMPUTE)
        self.algorithm.release.set()
        try:
            self.assertTrue(compute.wait_for_owner_exit("builtin.spectral_analysis", timeout=4))
        finally:
            compute.resume_owner("builtin.spectral_analysis")
        self.assertTrue(self.algorithm.returned.is_set())

    def _terminal(self):
        deadline = time.monotonic() + 4
        while True:
            self.app.processEvents()
            result = self._command("builtin.spectral_analysis:get_analysis_task", task_id=self.task_id)
            self.assertEqual(result["task_id"], self.task_id)
            if result["state"] in ("succeeded", "failed", "cancelled"):
                self.app.processEvents()
                return result
            self.assertLess(time.monotonic(), deadline, result)
            time.sleep(0.005)

    def _page_ids(self):
        return {page.page_id for page in self.ws.list_pages()}

    def _assert_discarded(self, *, cancelled=False, before_delivery=None):
        before = self._page_ids()
        self._finish_worker()
        if before_delivery:
            self.assertEqual(self.author.created, [])
            before_delivery()
        result = self._terminal()
        self.assertIn(result["state"], ("cancelled",) if cancelled else ("failed", "cancelled"), result)
        self.assertFalse(result.get("page_id"), result)
        self.assertEqual(self.author.created, [])
        self.assertEqual(self._page_ids(), before)

    def test_switching_focus_keeps_the_original_parent_source_and_values(self):
        self.assertEqual(self.ws.active_page().page_id, self.a.page_id)
        self._start()
        self.assertTrue(self.ws.activate_page(self.b.page_id).ok)
        self._finish_worker()
        result = self._terminal()
        self.assertEqual(result["state"], "succeeded", result)
        self.assertEqual([event["page_id"] for event in self.author.created], [result["page_id"]])
        page = self.ws.get_page(result["page_id"])
        self.assertEqual((page.parent_page_id, page.source_id), (self.a.page_id, self.a.source_id))
        self.assertEqual(self.ws.active_page().page_id, self.b.page_id)
        np.testing.assert_array_equal(page.provenance["params"]["base_curve"]["y_data"], [6.] * 7)

    def test_selection_revision_changes_even_if_original_bounds_are_restored(self):
        self._start()
        revision = self.box["revision"]
        for bounds in ([-1., 0., -2., 0., -3., -1.], [-0.5, 0.5, -1., 1., -2., -1.]):
            reply = self.author.crop.commit_selection_update(
                self.a.page_id, op="update", selection_id=self.box["selection_id"],
                expected_revision=revision, bounds=bounds,
            )
            self.assertTrue(reply["ok"], reply)
            self.assertGreater(reply["revision"], revision)
            revision = reply["revision"]
        self._assert_discarded()

    def test_page_parameter_revision_invalidates_running_task(self):
        self._start()
        updated = self.ws.update_page_params(self.a.page_id, {"frame_index": 0}, recompute=False)
        self.assertTrue(updated.ok, updated)
        self._assert_discarded()

    def test_new_generation_of_same_source_invalidates_running_task(self):
        def generation():
            return next(s.data_generation for s in self.ws.list_sources() if s.source_id == self.a.source_id)

        self._start()
        old = generation()
        changed = self._command("builtin.data.apply_calibration", source_id=self.a.source_id,
                                expected_data_generation=old, kind="energy", e=np.linspace(-2.9, 0.1, 7))
        self.assertTrue(changed.ok, changed)
        self.assertNotEqual(generation(), old)
        self._assert_discarded()

    def test_unloaded_source_cannot_redirect_output_to_other_source(self):
        self._start()
        self.assertTrue(self.ws.activate_page(self.b.page_id).ok)
        unloaded = self._command("builtin.data.unload_source", source_id=self.a.source_id)
        self.assertTrue(unloaded.ok, unloaded)
        self._assert_discarded()
        self.assertEqual(self.ws.active_page().page_id, self.b.page_id)

    def test_replacement_between_worker_exit_and_qt_delivery_rejects_old_result(self):
        self._start()
        preview = self.kernel.plugin_manager().preview_impact("lab_delay", action="upgrade")
        self.assertTrue(preview["running_tasks"], preview)
        replacement = _DelayedSpectrum()
        self.addCleanup(replacement.release.set)

        def replace_algorithm():
            receipt = self.kernel.reload_plugin("lab_delay", plugin=replacement)
            self.assertTrue(receipt.ok, receipt)
            self.assertNotEqual(receipt.old_instance_token, receipt.new_instance_token)

        self._assert_discarded(before_delivery=replace_algorithm)
        self.assertFalse(replacement.started.is_set())

    def test_cancelled_task_discards_successful_late_return(self):
        self._start()
        reply = self._command("builtin.spectral_analysis:cancel_analysis_task", task_id=self.task_id)
        self.assertEqual(reply["task_id"], self.task_id)
        self._assert_discarded(cancelled=True)
