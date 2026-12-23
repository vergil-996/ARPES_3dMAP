# -*- coding: utf-8 -*-
"""阶段三验收：参数契约（自动表单与完整自定义编辑器）、ext.denoise_methods 端到端与缺失步骤复现。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Mapping

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication, QDoubleSpinBox, QSpinBox, QVBoxLayout, QWidget

from bandscope.builtin.denoise.catalog import DenoiseStepRequest
from bandscope.builtin.denoise.entry import DenoisePlugin, make_agent_tools
from bandscope.builtin.denoise.pipeline import PIPELINE_SERVICE_ID
from bandscope.builtin.denoise.pipeline_widget import DenoisePipelineWidget
from bandscope.builtin.denoise.widgets import DenoiseCard
from bandscope.contracts.data import AxisSpec, DataKind, DataScope, DataSnapshot
from bandscope.contracts.errors import ErrorCode
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import CORE_COMPUTE, CORE_DATA, EXT_DENOISE_METHODS
from bandscope.kernel import lifecycle
from bandscope.processing import denoise_config
from bandscope.processing.denoise_engines import DenoiseEngines
from tests.builtin.test_denoise_support import FakeComputeService, FakeDataService


def _energy_band_schema() -> ParameterSchema:
    def _validate(params: Mapping[str, Any], _shape):
        if int(params["e_start"]) > int(params["e_end"]):
            raise ValueError("起始能量索引不能大于结束能量索引")
        return dict(params)

    return ParameterSchema(
        param_version="1",
        fields=(
            ParameterFieldSpec("e_start", "起始索引", "int", default=0, min_value=0, max_value=100, step=1),
            ParameterFieldSpec("e_end", "结束索引", "int", default=4, min_value=0, max_value=100, step=1),
            ParameterFieldSpec("gain", "增益系数", "float", default=1.0, min_value=0.1, max_value=10.0, step=0.1),
        ),
        validator=_validate,
    )


class _FakeCustomEditor:
    """实现 CustomParameterEditor 协议的自定义参数编辑器（验证草稿/提交/重载封口）。"""

    def __init__(self, parent, ctx) -> None:
        self.ctx = ctx
        self.disposed = False
        self._widget = QWidget(parent)
        layout = QVBoxLayout(self._widget)
        self.e_start_box = QSpinBox(self._widget)
        self.e_start_box.setRange(0, 100)
        self.e_end_box = QSpinBox(self._widget)
        self.e_end_box.setRange(0, 100)
        self.gain_box = QDoubleSpinBox(self._widget)
        self.gain_box.setRange(0.1, 10.0)
        layout.addWidget(self.e_start_box)
        layout.addWidget(self.e_end_box)
        layout.addWidget(self.gain_box)
        self.load_params(ctx.params, revision=ctx.revision)

    def widget(self):
        return self._widget

    def load_params(self, params, *, revision):
        self.e_start_box.setValue(int(params.get("e_start", 0)))
        self.e_end_box.setValue(int(params.get("e_end", 4)))
        self.gain_box.setValue(float(params.get("gain", 1.0)))

    def draft_params(self):
        return {
            "e_start": int(self.e_start_box.value()),
            "e_end": int(self.e_end_box.value()),
            "gain": float(self.gain_box.value()),
        }

    def set_and_commit(self, e_start: int, e_end: int, gain: float) -> None:
        self.e_start_box.setValue(e_start)
        self.e_end_box.setValue(e_end)
        self.gain_box.setValue(gain)
        if self.ctx.on_commit:
            self.ctx.on_commit(self.draft_params())

    def dispose(self) -> None:
        self.disposed = True


class _LabFilterPlugin(BandScopePlugin):
    """第三方独立去噪算法插件：按能量索引区间缩放（支持 3D、4D 逐帧与 4D 跨帧）。"""

    def __init__(
        self,
        *,
        version: str = "1.0",
        param_version: str = "1",
        custom_editor_factory=None,
        frame_mode: str = "per_frame",
        applicable_dims=("3d", "4d_per_frame"),
        bad_output: bool = False,
        extra_offset: float = 0.0,
    ) -> None:
        self._ver = version
        self._pver = param_version
        self._editor_factory = custom_editor_factory
        self._frame_mode = frame_mode
        self._dims = tuple(applicable_dims)
        self._bad_output = bad_output
        self._extra_offset = extra_offset

    def activate(self, ctx) -> None:
        schema = _energy_band_schema()
        if self._pver != "1":
            schema = ParameterSchema(
                param_version=self._pver,
                fields=schema.fields,
                validator=schema.validator,
            )

        def _compute(req: DenoiseStepRequest, *, cancel=None, progress=None):
            if self._bad_output:
                return np.zeros((2, 2), dtype=np.float32)  # 故意返回错误形状
            assert not req.array.flags.writeable, "去噪算法收到的数组必须只读"
            out = np.array(req.array, dtype=np.float32, copy=True)
            s = int(req.params["e_start"])
            e = int(req.params["e_end"]) + 1
            gain = float(req.params["gain"])
            if out.ndim == 3:
                out[:, :, s:e] = out[:, :, s:e] * gain + self._extra_offset
            elif out.ndim == 4:
                # 跨帧模式：沿帧平均再缩放
                mean_frame = np.mean(out[:, :, s:e, :], axis=3, keepdims=True)
                out[:, :, s:e, :] = mean_frame * gain + self._extra_offset
            return out

        ctx.extensions.register(
            EXT_DENOISE_METHODS,
            "lab_filter:adaptive",
            _compute,
            version=self._ver,
            accepts=">=1,<2",
            entry="adaptive",
            param_version=self._pver,
            display_name="能量区间自适应滤波",
            description="按能量区间设置增益",
            applicable_dims=self._dims,
            metadata={
                "badge": "AF",
                "english_name": "Adaptive Energy Filter",
                "frame_mode": self._frame_mode,
                "schema": schema,
                "custom_editor_factory": self._editor_factory,
            },
        )


class Stage3DenoiseExtensibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _boot_env(self, tmp: str, array: np.ndarray):
        kernel = lifecycle.KernelRuntime(data_root=Path(tmp) / "data")
        data = FakeDataService(array, source_id="src-s3", generation=11)
        compute = FakeComputeService("sync")
        kernel.services.register(CORE_DATA, data, version="2.0", owner_plugin_id="builtin.data", role="core_provider")
        kernel.services.register(CORE_COMPUTE, compute, version="2.0", owner_plugin_id="builtin.data", role="core_provider")
        denoise = DenoisePlugin()
        kernel.activate_plugin_object(denoise, plugin_id="builtin.denoise", version="2.0.0")
        return kernel, denoise, data, compute

    def test_six_builtin_methods_match_pre_change_engine_numerically(self):
        rng = np.random.default_rng(123)
        arr = rng.normal(loc=10.0, scale=2.0, size=(16, 16, 17)).astype(np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            kernel, denoise, _data, _compute = self._boot_env(tmp, arr)
            try:
                pipeline = denoise.pipeline
                for name in (
                    denoise_config.GAUSSIAN_METHOD_NAME,
                    denoise_config.MEDIAN_METHOD_NAME,
                    denoise_config.SG_METHOD_NAME,
                    denoise_config.WAVELET_METHOD_NAME,
                    denoise_config.NLM_METHOD_NAME,
                    denoise_config.LOW_RANK_METHOD_NAME,
                ):
                    params = denoise_config.default_method_params(name)
                    if name == denoise_config.WAVELET_METHOD_NAME:
                        params["level"] = 1
                    elif name == denoise_config.LOW_RANK_METHOD_NAME:
                        params["rank"] = 2
                    expected = DenoiseEngines.apply_pipeline(arr, [{"label": name, "params": params}])
                    pipeline.set_pipeline([{"id": f"n-{name}", "label": name, "params": params}])
                    receipt = pipeline.apply_async()
                    self.assertTrue(receipt["ok"], f"{name}: {receipt}")
                    actual = pipeline.result_array()
                    np.testing.assert_allclose(actual, expected, rtol=1e-6, atol=1e-6, err_msg=name)
            finally:
                kernel.shutdown()

    def test_external_algorithm_in_popup_duplicate_nodes_form_custom_and_agent_equivalence(self):
        rng = np.random.default_rng(7)
        arr = rng.uniform(1.0, 5.0, size=(4, 4, 6)).astype(np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            kernel, denoise, _data, _compute = self._boot_env(tmp, arr)
            try:
                # 1) 先用自动表单版本加载 lab_filter
                kernel.activate_plugin_object(_LabFilterPlugin(), plugin_id="lab_filter", version="1.0.0")
                pipeline = denoise.pipeline

                # 原有“添加去噪步骤”弹窗包含 6 个内置 + 1 个外部算法
                widget = DenoisePipelineWidget(catalog=pipeline.catalog)
                self.addCleanup(widget.close)
                self.addCleanup(widget.deleteLater)
                choice_names = [c.name for c in widget.method_popup.choices]
                self.assertEqual(choice_names[:6], list(denoise_config.DENOISE_METHODS[1:]))
                self.assertIn("lab_filter:adaptive", choice_names)

                # 添加两个同一外部算法节点，夹在内置方法中间，各自独立参数
                widget._add_node(denoise_config.GAUSSIAN_METHOD_NAME)
                widget._add_node("lab_filter:adaptive")
                widget._add_node("lab_filter:adaptive")
                widget._add_node(denoise_config.MEDIAN_METHOD_NAME)
                nodes = widget.export_state()["nodes"]
                self.assertEqual(len(nodes), 4)
                n1_id, n2_id = nodes[1]["id"], nodes[2]["id"]
                self.assertNotEqual(n1_id, n2_id)

                # 通过自动表单编辑节点 1 和节点 2 为不同参数
                dlg1 = widget.open_parameter_dialog(n1_id)
                dlg1._controls["e_start"].setValue(0)
                dlg1._controls["e_end"].setValue(2)
                dlg1._controls["gain"].setValue(2.0)
                dlg1._dirty = True
                dlg1._commit_now()

                dlg2 = widget.open_parameter_dialog(n2_id)
                dlg2._controls["e_start"].setValue(3)
                dlg2._controls["e_end"].setValue(5)
                dlg2._controls["gain"].setValue(3.0)
                dlg2._dirty = True
                dlg2._commit_now()

                form_nodes = widget.export_state()["nodes"]
                self.assertEqual(form_nodes[1]["params"], {"e_start": 0, "e_end": 2, "gain": 2.0})
                self.assertEqual(form_nodes[2]["params"], {"e_start": 3, "e_end": 5, "gain": 3.0})
                pipeline.set_pipeline(form_nodes)
                self.assertTrue(pipeline.apply_async()["ok"])
                form_result = np.array(pipeline.result_array(), copy=True)

                # 2) 重载 lab_filter 为带自定义编辑器的版本 -> 旧编辑器被封口，新自定义编辑器产生一致结果
                created_editors = []

                def _factory(parent, ctx):
                    ed = _FakeCustomEditor(parent, ctx)
                    created_editors.append(ed)
                    return ed

                old_dlg = dlg1
                kernel.reload_plugin("lab_filter", plugin=_LabFilterPlugin(custom_editor_factory=_factory))
                widget.handle_catalog_changed({"action": "contribution_registered", "contribution_id": "lab_filter:adaptive"})
                # 旧窗口滞后提交必须被拒收
                old_dlg.committed.emit(n1_id, {"e_start": 0, "e_end": 1, "gain": 9.9})
                self.assertEqual(widget._node(n1_id)["params"]["gain"], 2.0)

                # 用自定义编辑器设置相同参数
                widget_custom = DenoisePipelineWidget(catalog=pipeline.catalog)
                self.addCleanup(widget_custom.close)
                self.addCleanup(widget_custom.deleteLater)
                widget_custom.restore_state({"nodes": [
                    {"id": "g0", "label": denoise_config.GAUSSIAN_METHOD_NAME, "params": form_nodes[0]["params"]},
                    {"id": "a1", "method_id": "lab_filter:adaptive", "params": {"e_start": 0, "e_end": 1, "gain": 1.0}},
                    {"id": "a2", "method_id": "lab_filter:adaptive", "params": {"e_start": 0, "e_end": 1, "gain": 1.0}},
                    {"id": "m0", "label": denoise_config.MEDIAN_METHOD_NAME, "params": form_nodes[3]["params"]},
                ]})
                cdlg1 = widget_custom.open_parameter_dialog("a1")
                cdlg2 = widget_custom.open_parameter_dialog("a2")
                self.assertIsNotNone(cdlg1._custom_editor)
                self.assertIsNotNone(cdlg2._custom_editor)
                cdlg1._custom_editor.set_and_commit(0, 2, 2.0)
                cdlg2._custom_editor.set_and_commit(3, 5, 3.0)
                custom_nodes = widget_custom.export_state()["nodes"]
                self.assertEqual(custom_nodes[1]["params"], form_nodes[1]["params"])
                self.assertEqual(custom_nodes[2]["params"], form_nodes[2]["params"])
                pipeline.set_pipeline(custom_nodes)
                self.assertTrue(pipeline.apply_async()["ok"])
                np.testing.assert_allclose(pipeline.result_array(), form_result, rtol=1e-6, atol=1e-6)

                # 3) 通过 Agent 工具查询与执行 -> 参数与数值完全一致
                tools = {tool.tool_id: tool for tool in make_agent_tools(pipeline)}
                listed = tools["builtin.denoise.list_methods"].handler({})
                self.assertTrue(listed["ok"])
                method_ids = [m["method_id"] for m in listed["methods"]]
                self.assertIn("lab_filter:adaptive", method_ids)
                agent_res = tools["builtin.denoise.apply_pipeline"].handler({"nodes": custom_nodes, "apply": True})
                self.assertTrue(agent_res["ok"], agent_res)
                np.testing.assert_allclose(pipeline.result_array(), form_result, rtol=1e-6, atol=1e-6)
            finally:
                kernel.shutdown()

    def test_custom_editor_init_failure_falls_back_to_auto_form(self):
        arr = np.ones((4, 4, 5), dtype=np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            kernel, denoise, _data, _compute = self._boot_env(tmp, arr)
            try:
                def _broken_factory(_parent, _ctx):
                    raise RuntimeError("custom widget crashed")

                kernel.activate_plugin_object(
                    _LabFilterPlugin(custom_editor_factory=_broken_factory),
                    plugin_id="lab_filter",
                    version="1.0.0",
                )
                widget = DenoisePipelineWidget(catalog=denoise.pipeline.catalog)
                self.addCleanup(widget.close)
                self.addCleanup(widget.deleteLater)
                widget._add_node("lab_filter:adaptive")
                nid = widget.export_state()["nodes"][0]["id"]
                dlg = widget.open_parameter_dialog(nid)
                self.assertIsNone(dlg._custom_editor)
                # 存在字段声明时自动退回通用表单
                self.assertIn("gain", dlg._controls)
                self.assertIn("e_start", dlg._controls)
            finally:
                kernel.shutdown()

    def test_missing_step_preserve_refuse_confirm_skip_and_reinstall_roundtrip(self):
        rng = np.random.default_rng(42)
        arr = rng.uniform(1.0, 5.0, size=(4, 4, 6)).astype(np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            kernel, denoise, _data, _compute = self._boot_env(tmp, arr)
            try:
                kernel.activate_plugin_object(_LabFilterPlugin(), plugin_id="lab_filter", version="1.0.0")
                pipeline = denoise.pipeline
                nodes = [
                    {"id": "n1", "label": denoise_config.GAUSSIAN_METHOD_NAME, "params": {"sigma_kx": 0.5, "sigma_ky": 0.5, "sigma_e": 0.5}},
                    {"id": "n2", "method_id": "lab_filter:adaptive", "params": {"e_start": 1, "e_end": 4, "gain": 2.5}},
                    {"id": "n3", "label": denoise_config.MEDIAN_METHOD_NAME, "params": {"size_kx": 3, "size_ky": 3, "size_e": 3}},
                ]
                pipeline.set_pipeline(nodes)
                self.assertTrue(pipeline.apply_async()["ok"])
                complete_result = np.array(pipeline.result_array(), copy=True)
                self.assertTrue(pipeline.execution_record()["complete"])
                saved_recipe_state = pipeline.state_snapshot()

                # 卸载/停用 lab_filter 后恢复配方：保留全部 3 个节点与原参数
                kernel.deactivate_plugin("lab_filter")
                pipeline.restore_state(saved_recipe_state)
                restored_nodes = pipeline.current_nodes()
                self.assertEqual(len(restored_nodes), 3)
                self.assertEqual(restored_nodes[1]["method_id"], "lab_filter:adaptive")
                self.assertEqual(restored_nodes[1]["params"], {"e_start": 1, "e_end": 4, "gain": 2.5})
                self.assertTrue(restored_nodes[1]["enabled"])

                # 缺失期间另存配方仍完整保留 3 个节点
                resaved_while_missing = pipeline.state_snapshot()
                self.assertEqual(len(resaved_while_missing["nodes"]), 3)
                self.assertEqual(resaved_while_missing["nodes"][1]["params"]["gain"], 2.5)

                # 未确认跳过时阻止计算并保留上一次结果
                blocked = pipeline.apply_async(allow_skip_missing=False)
                self.assertFalse(blocked["ok"])
                self.assertEqual(blocked["code"], ErrorCode.MISSING_STEP_CONFIRMATION.value)
                self.assertEqual(len(blocked["missing_nodes"]), 1)
                self.assertEqual(blocked["missing_nodes"][0]["method_id"], "lab_filter:adaptive")

                # 明确确认跳过后生成新结果并记录差异（原配方仍保留 3 个步骤）
                skipped_ok = pipeline.apply_async(allow_skip_missing=True)
                self.assertTrue(skipped_ok["ok"], skipped_ok)
                rec = pipeline.execution_record()
                self.assertFalse(rec["complete"])
                self.assertEqual(len(rec["executed_steps"]), 2)
                self.assertEqual([s["method_id"] for s in rec["skipped_steps"]], ["lab_filter:adaptive"])
                self.assertEqual(len(pipeline.current_nodes()), 3)
                # 跳过后结果应等于仅执行高斯+中值，且不同于完整结果
                only_gm = DenoiseEngines.apply_pipeline(arr, [nodes[0], nodes[2]])
                np.testing.assert_allclose(pipeline.result_array(), only_gm, rtol=1e-6, atol=1e-6)
                self.assertFalse(np.allclose(pipeline.result_array(), complete_result))

                # 重装插件并重开缺失期间另存的配方 -> 可完整复算回原始结果
                kernel.activate_plugin_object(_LabFilterPlugin(), plugin_id="lab_filter", version="1.0.0")
                pipeline.restore_state(resaved_while_missing)
                full_again = pipeline.apply_async(allow_skip_missing=False)
                self.assertTrue(full_again["ok"], full_again)
                self.assertTrue(pipeline.execution_record()["complete"])
                np.testing.assert_allclose(pipeline.result_array(), complete_result, rtol=1e-6, atol=1e-6)
            finally:
                kernel.shutdown()

    def test_bad_output_and_4d_per_frame_and_cross_frame(self):
        rng = np.random.default_rng(9)
        arr4 = rng.uniform(1.0, 4.0, size=(3, 3, 5, 4)).astype(np.float32)
        with tempfile.TemporaryDirectory() as tmp:
            kernel, denoise, _data, _compute = self._boot_env(tmp, arr4)
            try:
                pipeline = denoise.pipeline
                # 先算一次成功结果
                pipeline.set_pipeline([{"id": "g", "label": denoise_config.GAUSSIAN_METHOD_NAME}])
                self.assertTrue(pipeline.apply_async()["ok"])
                good_result = np.array(pipeline.result_array(), copy=True)

                # 错误输出形状不得覆盖最近成功结果
                kernel.activate_plugin_object(_LabFilterPlugin(bad_output=True), plugin_id="lab_filter", version="1.0.0")
                pipeline.set_pipeline([{"id": "bad", "method_id": "lab_filter:adaptive"}])
                res_bad = pipeline.apply_async()
                self.assertFalse(res_bad["ok"])
                np.testing.assert_allclose(pipeline.result_array(), good_result)

                # 4D 逐帧
                kernel.reload_plugin(
                    "lab_filter",
                    plugin=_LabFilterPlugin(frame_mode="per_frame", applicable_dims=("3d", "4d_per_frame")),
                )
                pipeline.set_pipeline([{"id": "pf", "method_id": "lab_filter:adaptive", "params": {"e_start": 0, "e_end": 4, "gain": 2.0}}])
                self.assertTrue(pipeline.apply_async()["ok"])
                np.testing.assert_allclose(pipeline.result_array(), arr4 * 2.0, rtol=1e-6, atol=1e-6)

                # 4D 跨帧
                kernel.reload_plugin(
                    "lab_filter",
                    plugin=_LabFilterPlugin(frame_mode="cross_frame", applicable_dims=("4d_cross_frame",)),
                )
                pipeline.set_pipeline([{"id": "cf", "method_id": "lab_filter:adaptive", "params": {"e_start": 0, "e_end": 4, "gain": 2.0}}])
                self.assertTrue(pipeline.apply_async()["ok"])
                expected_cf = np.broadcast_to(np.mean(arr4, axis=3, keepdims=True) * 2.0, arr4.shape)
                np.testing.assert_allclose(pipeline.result_array(), expected_cf, rtol=1e-6, atol=1e-6)
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
