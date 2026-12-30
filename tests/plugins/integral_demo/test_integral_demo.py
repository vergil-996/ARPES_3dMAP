# -*- coding: utf-8 -*-
"""「二维积分演示」2.0：纯数值、卡片、异步任务、取消与代次守卫。"""
from __future__ import annotations

import json
import os
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.contracts.compute import TaskState
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import TaskCancelledError
from bandscope.contracts.services import EXT_AGENT_TOOLS, EXT_UI_SLOTS
from bandscope.contracts.services import WorkspaceReceipt
from plugins.integral_demo import analysis as demo_analysis
from plugins.integral_demo.analysis import (
    AXIS_X,
    AXIS_Y,
    CHUNK,
    build_generic_curve_params,
    integrate_along,
    run_integral,
)
from plugins.integral_demo.entry import PLUGIN_VERSION, IntegralDemoPlugin, IntegralDemoRuntime
from plugins.integral_demo.panel import IntegralDemoCard
from tests.support.plugin2_harness import HarnessKernel


class _Token:
    def __init__(self, cancel_after=None):
        self.cancelled = False
        self.checks = 0
        self.cancel_after = cancel_after

    def cancel(self):
        self.cancelled = True

    def raise_if_cancelled(self):
        self.checks += 1
        if self.cancel_after is not None and self.checks >= int(self.cancel_after):
            self.cancelled = True
        if self.cancelled:
            raise TaskCancelledError("cancelled")


def make_snapshot(data=None, *, x=None, y=None, generation=7):
    data = np.asarray(data if data is not None else [[1.0, 2.0, 3.0], [4.0, 5.0, 6.0]], dtype=np.float64)
    ny, nx = data.shape
    x = np.asarray(x if x is not None else np.arange(nx, dtype=float) * 0.5, dtype=float)
    y = np.asarray(y if y is not None else np.arange(ny, dtype=float) * 2.0, dtype=float)
    x_axis = AxisSpec("X", "kx", "1/Å", x, True, True)
    y_axis = AxisSpec("Y", "E", "eV", y, True, True)
    return DataSnapshot(
        scope=DataScope.DISPLAYED_CURRENT,
        kind=DataKind.MAP_2D,
        source_id="source-1",
        array=data,
        axes=(x_axis, y_axis),
        data_generation=int(generation),
        page_id="page-1",
        view_id="view-1",
    )


def make_inputs(data=None, *, x=None, y=None, generation=7):
    snapshot = make_snapshot(data, x=x, y=y, generation=generation)
    x_axis, y_axis = snapshot.axes
    return {
        "data": snapshot.array,
        "x_values": x_axis.values,
        "y_values": y_axis.values,
        "x_label": x_axis.label,
        "x_unit": x_axis.unit,
        "y_label": y_axis.label,
        "y_unit": y_axis.unit,
        "x_axis_key": "X",
        "y_axis_key": "Y",
        "source_title": "kx-E 积分结果",
        "page_id": "page-1",
        "data_generation": int(generation),
    }, snapshot


class IntegrateTests(unittest.TestCase):
    def test_integrate_along_x_sums_over_columns(self):
        data = np.arange(12.0).reshape(3, 4) ** 2
        result = integrate_along(data, AXIS_X)
        np.testing.assert_array_equal(result, data.sum(axis=1))

    def test_integrate_along_y_sums_over_rows(self):
        data = np.arange(12.0).reshape(3, 4) ** 2
        result = integrate_along(data, AXIS_Y)
        np.testing.assert_array_equal(result, data.sum(axis=0))

    def test_result_is_bitwise_identical_to_numpy(self):
        rng = np.random.default_rng(20261006)
        data = rng.random((17, 23))
        for axis in (AXIS_X, AXIS_Y):
            with self.subTest(axis=axis):
                reference = data.sum(axis=1 if axis == AXIS_X else 0)
                self.assertTrue(
                    np.array_equal(integrate_along(data, axis), reference),
                    "分块求和必须与 NumPy 参考逐位一致",
                )

    def test_unknown_axis_is_rejected(self):
        with self.assertRaises(ValueError):
            integrate_along(np.zeros((2, 2)), "z")

    def test_non_2d_is_rejected(self):
        with self.assertRaises(ValueError):
            integrate_along(np.zeros(3), AXIS_X)

    def test_cancel_is_checked_between_chunks(self):
        token = _Token()
        token.cancel()
        with self.assertRaises(TaskCancelledError):
            integrate_along(np.zeros((4, 4)), AXIS_X, cancel=token, chunk=1)
        self.assertGreaterEqual(token.checks, 1)
        token = _Token(cancel_after=2)
        with self.assertRaises(TaskCancelledError):
            integrate_along(np.zeros((4, 4)), AXIS_X, cancel=token, chunk=1)
        self.assertGreaterEqual(token.checks, 2)

    def test_small_input_uses_a_single_chunk(self):
        data = np.arange(600.0).reshape(20, 30) / 7.0
        self.assertTrue(np.array_equal(integrate_along(data, AXIS_X), data.sum(axis=1)))
        self.assertTrue(np.array_equal(integrate_along(data, AXIS_Y), data.sum(axis=0)))


class RunIntegralTests(unittest.TestCase):
    def test_missing_samples_are_not_summed_or_reported_as_zero(self):
        inputs, snapshot = make_inputs([[1., 2., 1000.], [4., np.nan, np.inf]])
        valid = np.array([[True, True, False], [False, True, True]])
        inputs["mask"] = valid
        for axis, expected in (("x", [3., np.nan]), ("y", [1., 2., np.nan])):
            with self.subTest(axis=axis):
                result = run_integral(inputs, {"axis": axis, "chunk": 1}, _Token())
                np.testing.assert_allclose(result["y_data"], expected)
        self.assertEqual(snapshot.array[0, 2], 1000.)
        self.assertTrue(valid[1, 1])

    def test_curve_uses_the_other_axis_and_keeps_units(self):
        inputs, snapshot = make_inputs()
        result = run_integral(inputs, {"axis": AXIS_X}, _Token())
        np.testing.assert_array_equal(result["x_data"], snapshot.axes[1].values)
        np.testing.assert_array_equal(result["y_data"], np.asarray(snapshot.array).sum(axis=1))
        self.assertEqual(result["x_label"], "E")
        self.assertEqual(result["x_unit"], "eV")
        self.assertEqual(result["xlabel"], "E (eV)")
        self.assertEqual(result["ylabel"], "Intensity (a.u.)")
        self.assertIn("沿 x 轴积分", result["title"])
        self.assertEqual(result["axis"], AXIS_X)
        self.assertEqual(result["source_page"], "page-1")
        self.assertEqual(result["source_shape"], [2, 3])
        self.assertEqual(result["x_axis_key"], "Y")

    def test_integrate_along_y_returns_the_x_axis(self):
        inputs, snapshot = make_inputs()
        result = run_integral(inputs, {"axis": AXIS_Y}, _Token())
        np.testing.assert_array_equal(result["x_data"], snapshot.axes[0].values)
        self.assertEqual(result["x_unit"], "1/Å")
        self.assertEqual(result["xlabel"], "kx (1/Å)")
        self.assertEqual(result["x_axis_key"], "X")

    def test_source_intensity_is_untouched(self):
        inputs, snapshot = make_inputs()
        before = snapshot.array.tobytes()
        run_integral(inputs, {"axis": AXIS_X}, _Token())
        self.assertEqual(snapshot.array.tobytes(), before)
        self.assertFalse(snapshot.array.flags.writeable)

    def test_unknown_axis_raises(self):
        inputs, _snapshot = make_inputs()
        with self.assertRaises(ValueError):
            run_integral(inputs, {"axis": "q"}, _Token())


class GenericCurveParamsTests(unittest.TestCase):
    def test_build_params_matches_generic_curve_snapshot_shape(self):
        inputs, _snapshot = make_inputs()
        result = run_integral(inputs, {"axis": AXIS_X}, _Token())
        params = build_generic_curve_params(result)
        base = params["base_curve"]
        self.assertEqual(base["curve_kind"], "plugin_curve")
        self.assertEqual(len(base["x_data"]), len(base["y_data"]))
        self.assertEqual(base["xlabel"], "E (eV)")
        self.assertIn("沿 x 轴积分", base["title"])
        self.assertEqual(params["plugin_analysis"]["axis"], AXIS_X)
        self.assertEqual(params["plugin_analysis"]["source_page"], "page-1")


class FakeSettingsStore:
    def __init__(self):
        self.values = {}

    def get(self, key, default=None):
        return self.values.get(key, default)

    def set(self, key, value):
        self.values[key] = value

    def delete(self, key):
        self.values.pop(key, None)

    def all(self):
        return dict(self.values)

    def clear(self):
        self.values.clear()


class FakeContext:
    def __init__(self):
        self.plugin_id = "integral_demo"
        self.instance_token = "tok"
        self._store = FakeSettingsStore()

    def settings_store(self):
        return self._store

    def publish(self, topic, payload):
        return None


class FakePage:
    def __init__(self, page_id="page-1", title="kx-E 积分结果"):
        self.page_id = page_id
        self.source_id = "source-1"
        self.title = title
        self.page_kind = "probe:map2d"
        self.provenance = {"params": {}}


class FakeWorkspace:
    def __init__(self):
        self.page = FakePage()
        self.view = SimpleNamespace(view_id="view-1", page_id="page-1")
        self.source_generation = 7
        self.created = []
        self.focused = "page-1"

    def active_view(self):
        return self.view

    def active_page(self):
        return self.page

    def list_sources(self):
        return [SimpleNamespace(source_id="source-1", data_generation=self.source_generation)]

    def get_page(self, page_id):
        return self.page if str(page_id) == self.page.page_id else None

    def create_page(self, page_kind, **kwargs):
        self.created.append((page_kind, dict(kwargs)))
        new_page = FakePage("page-new", title=kwargs.get("title", ""))
        new_page.page_kind = page_kind
        return WorkspaceReceipt(
            ok=True,
            code="ok",
            message="created",
            source_id=kwargs.get("source_id"),
            page_id=new_page.page_id,
            view_id=None,
            page_registered=True,
            view_opened=False,
            focused=False,
        )


class FakeCanvas:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot
        self.refreshed = []

    def capture_view_snapshot(self, view_id):
        return self.snapshot

    def attached_views(self):
        return ("view-1",)

    def refresh_view(self, view_id):
        self.refreshed.append(view_id)


class FakeData:
    def __init__(self, snapshot=None):
        self.snapshot = snapshot
        self.calls = []

    def capture_view_data(self, **kwargs):
        self.calls.append(kwargs)
        if self.snapshot is None:
            raise RuntimeError("unavailable")
        return self.snapshot


class FakeHandle:
    def __init__(self, task_id, state=TaskState.SUCCEEDED, *, result=None, error_code=""):
        self.task_id = task_id
        self._state = state
        self._result = result
        self.error_code = error_code
        self.error_message = ""
        self.cancel_requested = 0

    def cancel(self):
        self.cancel_requested += 1
        self._state = TaskState.CANCELLED
        self.error_code = "cancelled"

    def done(self):
        return self._state in (
            TaskState.SUCCEEDED,
            TaskState.FAILED,
            TaskState.CANCELLED,
            TaskState.TIMEOUT,
        )

    def state(self):
        return self._state

    def result(self, *, timeout=None):
        if self._state is TaskState.SUCCEEDED:
            return self._result
        if self._state is TaskState.CANCELLED:
            raise TaskCancelledError("cancelled")
        raise RuntimeError("failed")


class FakeCompute:
    def __init__(self, *, auto_succeed=True, state=TaskState.SUCCEEDED):
        self.auto_succeed = auto_succeed
        self.state = state
        self.submitted = []
        self.handles = []

    def submit_task(self, fn, *, inputs, params, title="", owner_plugin_id="", data_generation=0,
                    timeout=60.0, heavy=False, on_finished=None):
        self.submitted.append(
            {"fn": fn, "inputs": inputs, "params": params, "title": title,
             "owner_plugin_id": owner_plugin_id, "data_generation": data_generation}
        )
        if self.auto_succeed:
            result = fn(inputs, params, _Token(), None)
            handle = FakeHandle(f"task-{len(self.handles) + 1}", self.state, result=result)
        else:
            handle = FakeHandle(f"task-{len(self.handles) + 1}", self.state)
        self.handles.append(handle)
        return handle


class RuntimeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def make_runtime(self, *, snapshot=None, auto_succeed=True):
        workspace = FakeWorkspace()
        snapshot = snapshot if snapshot is not None else make_snapshot()
        canvas = FakeCanvas(snapshot)
        data = FakeData(snapshot)
        compute = FakeCompute(auto_succeed=auto_succeed)
        runtime = IntegralDemoRuntime(
            FakeContext(),
            shell=None,
            workspace=workspace,
            data=data,
            compute=compute,
            canvas=canvas,
        )
        return runtime, workspace, canvas, data, compute

    def test_image_and_source_orders_produce_same_integral_even_on_square_maps(self):
        # 真值先按源的 (X,Y) 定义。两个实际入口均可能收到显式标记的页面快照。
        for nx in (3, 4):
            x = np.array([9., 3., 1., -6.])[:nx]
            y = np.array([3., 1., -2.])
            source = np.arange(nx * 3, dtype=float).reshape(nx, 3) * 3.75 + 1.75
            for via_canvas, order in ((True, (1, 0)), (False, (0, 1)), (False, (1, 0))):
                for masked in (True, False):
                    valid = np.ones_like(source, dtype=bool)
                    if masked:
                        valid[0, 1] = False
                        valid[-1, 0] = False
                    values = source.transpose(order)
                    mask = valid.transpose(order) if masked else None
                    snapshot = replace(make_snapshot(values, x=x, y=y), mask=mask,
                                       metadata={"array_axis_order": order})
                    for axis, dim, coords, label, role in (
                        ("x", 0, y, "E (eV)", "Y"), ("y", 1, x, "kx (1/Å)", "X"),
                    ):
                        with self.subTest(nx=nx, canvas=via_canvas, order=order, masked=masked, axis=axis):
                            rt, ws, canvas, data, _ = self.make_runtime(snapshot=snapshot)
                            self.addCleanup(rt.close)
                            if not via_canvas:
                                canvas.snapshot = None
                            response = rt.run_analysis(axis)
                            self.assertTrue(response["ok"], response)
                            self.assertEqual(len(data.calls), int(not via_canvas))
                            self.assertEqual(len(ws.created), 1)
                            curve = ws.created[0][1]["params"]["base_curve"]
                            np.testing.assert_allclose(curve["y_data"], np.where(valid, source, 0).sum(axis=dim))
                            np.testing.assert_array_equal(curve["x_data"], coords)
                            self.assertEqual(curve["xlabel"], label)
                            self.assertEqual(curve["x_axis_key"], role)
                            self.assertEqual(ws.focused, "page-1")

    def test_legacy_source_slice_and_already_transposed_canvas(self):
        source = np.array([[1., 2.], [10., 20.]])
        for rendered in (False, True):
            meta = {"slice": {"axis": "E", "index": 1}, "axes_roles": ["X", "Y"]}
            if rendered:
                meta["image_order"] = "yx"
                meta["array_axis_order"] = (0, 1)
            snapshot = replace(make_snapshot(source.T if rendered else source), metadata=meta)
            rt, ws, canvas, _, _ = self.make_runtime(snapshot=snapshot)
            self.addCleanup(rt.close)
            if not rendered:
                canvas.snapshot = None
            self.assertTrue(rt.run_analysis("x")["ok"])
            self.assertEqual(ws.created[0][1]["params"]["base_curve"]["y_data"], [11., 22.])

    def test_invalid_order_shape_or_mask_rejected_before_submit(self):
        base = make_snapshot()
        for snapshot in (
            replace(base, metadata={"array_axis_order": (1, 1)}),
            replace(base, metadata={"array_axis_order": (0, 1)}),
            replace(base, metadata={"array_axis_order": (True, False)}),
            replace(base, mask=np.ones((3, 2), dtype=bool)),
            replace(base, axes=(replace(base.axes[0], values=np.arange(6)), base.axes[1])),
            replace(base, axes=(replace(base.axes[0], values=np.array([0., np.nan, 4.])), base.axes[1])),
        ):
            rt, ws, _, _, compute = self.make_runtime(snapshot=snapshot)
            self.addCleanup(rt.close)
            response = rt.run_analysis("x")
            self.assertFalse(response["ok"])
            self.assertEqual(response["code"], "invalid_params")
            self.assertFalse(compute.submitted)
            self.assertFalse(ws.created)

    def test_run_analysis_registers_page_without_stealing_focus(self):
        runtime, workspace, canvas, data, compute = self.make_runtime()
        card = IntegralDemoCard(None, runtime)
        self.addCleanup(card.deleteLater)
        card.combo_axis.setCurrentIndex(card.combo_axis.findData(AXIS_Y))
        self.assertEqual(runtime.last_axis, AXIS_Y)
        result = runtime.run_analysis(card.selected_axis())
        self.assertTrue(result["ok"], result)
        self.assertEqual(len(compute.submitted), 1)
        submitted = compute.submitted[0]
        self.assertEqual(submitted["params"]["axis"], AXIS_Y)
        self.assertEqual(submitted["owner_plugin_id"], "integral_demo")
        self.assertIs(submitted["fn"], run_integral)
        self.assertEqual(len(workspace.created), 1)
        page_kind, kwargs = workspace.created[0]
        self.assertEqual(page_kind, "builtin:generic_curve")
        self.assertFalse(kwargs["open_view"])
        self.assertFalse(kwargs["activate"])
        self.assertEqual(workspace.focused, "page-1")
        self.assertEqual(card.status.text(), "分析完成：结果页已加入左侧页面树。")
        self.assertTrue(card.btn_run.isEnabled())
        self.assertFalse(card.btn_cancel.isEnabled())
        self.assertEqual(runtime.last_axis, AXIS_Y)

    def test_cancel_forwards_to_handle_and_sets_cancelled_status(self):
        runtime, workspace, _canvas, _data, compute = self.make_runtime(auto_succeed=False)
        compute.state = TaskState.RUNNING
        card = IntegralDemoCard(None, runtime)
        self.addCleanup(card.deleteLater)
        runtime.run_analysis(AXIS_X)
        self.assertFalse(card.btn_run.isEnabled())
        self.assertTrue(card.btn_cancel.isEnabled())
        result = runtime.cancel()
        self.assertTrue(result["ok"], result)
        self.assertEqual(compute.handles[0].cancel_requested, 1)
        self.assertIn("取消", card.status.text())
        runtime._on_task_finished_main(compute.handles[0])
        self.assertEqual(workspace.created, [])
        self.assertTrue(card.btn_run.isEnabled())
        self.assertEqual(card.status.text(), "已取消。")

    def test_busy_second_run_is_rejected(self):
        runtime, _workspace, _canvas, _data, compute = self.make_runtime(auto_succeed=False)
        compute.state = TaskState.RUNNING
        self.assertTrue(runtime.run_analysis(AXIS_X)["ok"])
        second = runtime.run_analysis(AXIS_X)
        self.assertFalse(second["ok"])
        self.assertEqual(second["code"], "task_busy")
        self.assertEqual(len(compute.submitted), 1)

    def test_unavailable_snapshot_reports_reason(self):
        runtime, workspace, canvas, data, compute = self.make_runtime()
        canvas.snapshot = None
        data.snapshot = None
        card = IntegralDemoCard(None, runtime)
        self.addCleanup(card.deleteLater)
        result = runtime.run_analysis(AXIS_X)
        self.assertFalse(result["ok"])
        self.assertEqual(compute.submitted, [])
        self.assertEqual(workspace.created, [])
        self.assertIn("二维结果页", card.status.text())

    def test_stale_generation_result_is_discarded(self):
        runtime, workspace, _canvas, _data, compute = self.make_runtime(auto_succeed=False)
        compute.state = TaskState.RUNNING
        card = IntegralDemoCard(None, runtime)
        self.addCleanup(card.deleteLater)
        self.assertTrue(runtime.run_analysis(AXIS_X)["ok"])
        workspace.source_generation = 8
        submitted = compute.submitted[0]
        result = submitted["fn"](submitted["inputs"], {"axis": AXIS_X}, _Token(), None)
        late_handle = FakeHandle("task-1", TaskState.SUCCEEDED, result=result)
        runtime._on_task_finished_main(late_handle)
        self.assertEqual(workspace.created, [])
        self.assertIn("代次", card.status.text())

    def test_generation_helper_detects_changed_or_missing_source(self):
        from plugins.integral_demo.entry import _source_generation_is_current

        workspace = FakeWorkspace()
        self.assertTrue(_source_generation_is_current(workspace, "source-1", 7))
        self.assertFalse(_source_generation_is_current(workspace, "source-1", 6))
        self.assertFalse(_source_generation_is_current(workspace, "missing", 7))
        workspace.source_generation = 9
        self.assertFalse(_source_generation_is_current(workspace, "source-1", 7))


class PluginTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_manifest_is_v2(self):
        manifest = json.loads(
            (Path(__file__).resolve().parents[3] / "plugins" / "integral_demo" / "plugin.json").read_text(
                encoding="utf-8"
            )
        )
        self.assertEqual(manifest["manifest_version"], 2)
        self.assertEqual(manifest["version"], "2.0.2")
        self.assertEqual(manifest["version"], PLUGIN_VERSION)
        self.assertEqual(manifest["api_version"], "2.0")
        self.assertEqual(manifest["requires_app"], ">=2.3.0,<3.0.0")
        self.assertEqual(manifest["contributes"]["ui_slots"], ["integral_demo:card"])
        self.assertEqual(
            set(manifest["contributes"]["agent_tools"]),
            {"integral_demo:analyze", "integral_demo:cancel"},
        )
        self.assertEqual(manifest["selftest"], {"numeric": "tests/selftest.json", "interaction": "tests/ui_selftest.py"})

    def test_harness_activation_state_and_release(self):
        kernel = HarnessKernel()
        plugin = IntegralDemoPlugin()
        instance = kernel.activate(plugin, plugin_id="integral_demo", version=PLUGIN_VERSION)
        try:
            slots = [
                getattr(item, "item_id", "")
                for item in kernel.contributions(EXT_UI_SLOTS)
            ]
            self.assertIn("integral_demo:card", slots)
            tools = [getattr(item, "tool_id", "") for item in kernel.contributions(EXT_AGENT_TOOLS)]
            self.assertIn("integral_demo:analyze", tools)
            self.assertEqual(plugin.export_state(), {"schema_version": 1, "axis": AXIS_X})
            plugin.restore_state({"axis": AXIS_Y})
            self.assertEqual(plugin.last_axis, AXIS_Y)
            self.assertEqual(plugin.export_state()["axis"], AXIS_Y)
            plugin.runtime.set_last_axis(AXIS_X)
            self.assertEqual(plugin.export_state()["axis"], AXIS_X)
        finally:
            instance.deactivate()
        self.assertEqual(kernel.contributions(EXT_UI_SLOTS), [])
        self.assertEqual(kernel.contributions(EXT_AGENT_TOOLS), [])
        self.assertFalse(instance.active)


if __name__ == "__main__":
    unittest.main()
