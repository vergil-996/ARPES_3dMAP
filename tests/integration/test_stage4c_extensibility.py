# -*- coding: utf-8 -*-
"""阶段 4C 联合验收：路径采样器（反向/非均匀轴/4D 跨帧）、外部能谱分析（发现/执行/重算/不兼容禁用）与外部定标求解器（取消/轴长不符/旧代次/确认提交）。"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from typing import Any, Dict, List

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
os.environ.setdefault("MPLBACKEND", "Agg")

import numpy as np
from PyQt5.QtWidgets import QApplication

from bandscope.builtin.calibration.entry import CalibrationPlugin
from bandscope.builtin.calibration.solvers import EVENT_CALIBRATION_APPLIED
from bandscope.builtin.canvas.entry import CanvasPlugin
from bandscope.builtin.crop_selection.entry import CropSelectionPlugin
from bandscope.builtin.crop_selection.service import CROP_SELECTION_SERVICE
from bandscope.builtin.data.entry import DataComputePlugin
from bandscope.builtin.display_controls.entry import DisplayControlsPlugin
from bandscope.builtin.export.entry import ExportPlugin
from bandscope.builtin.persistence.entry import PersistencePlugin
from bandscope.builtin.shell.entry import ShellPlugin
from bandscope.builtin.slicing.entry import SlicingPlugin
from bandscope.builtin.spectral_analysis.entry import SpectralAnalysisPlugin
from bandscope.builtin.workspace.entry import WorkspacePlugin
from bandscope.contracts.errors import BandScopeError, ErrorCode
from bandscope.contracts.params import ParameterFieldSpec, ParameterSchema
from bandscope.contracts.plugin import BandScopePlugin
from bandscope.contracts.services import (
    CORE_DATA,
    CORE_WORKSPACE,
    EXT_CALIBRATION_SOLVERS,
    EXT_PATH_SAMPLERS,
    EXT_SPECTRAL_ANALYSES,
)
from bandscope.kernel import lifecycle


class _CustomPathSamplerPlugin(BandScopePlugin):
    """第三方路径采样器：检验只读请求（反向/非均匀轴与帧号）并按路径采样。"""

    def __init__(self) -> None:
        self.seen_requests: List[Any] = []

    def activate(self, ctx) -> None:
        def _sample(req):
            self.seen_requests.append(req)
            if req.volume.flags.writeable or req.coords["X"].flags.writeable:
                raise AssertionError("PathSliceRequest arrays must be read-only")
            if req.params.get("bad_shape"):
                return {"k_coords": np.array([0.0, 1.0]), "intensity": np.zeros((3, 2))}
            # 沿 k 采样 5 个点，把每帧体数据均值按权重映射到 (5, nE)
            ne = int(req.coords["E"].size)
            k_coords = np.linspace(0.0, 1.0, 5, dtype=np.float64)
            mean_e = np.mean(req.volume, axis=(0, 1))  # shape (nE,)
            scale = float(req.params.get("weight", 1.0))
            intensity = np.tile(mean_e[None, :] * scale, (5, 1))
            return {
                "k_coords": k_coords,
                "energy_coords": np.array(req.coords["E"], dtype=np.float64),
                "intensity": intensity,
                "metadata": {"frame_index": req.frame_index, "thickness": req.thickness},
            }

        ctx.extensions.register(
            EXT_PATH_SAMPLERS,
            "lab_slice:weighted",
            _sample,
            version="1.0",
            accepts=">=1,<2",
            entry="weighted",
            display_name="实验室加权路径采样器",
        )


class _CustomSpectralAnalysisPlugin(BandScopePlugin):
    """第三方曲线能谱分析：要求 3D 数据与能量轴 E，可按参数缩放并支持重算。"""

    def activate(self, ctx) -> None:
        self.ctx = ctx
        schema = ParameterSchema(
            fields=(
                ParameterFieldSpec(
                    key="scale",
                    label="缩放系数",
                    kind="float",
                    default=2.0,
                    min_value=0.1,
                    max_value=100.0,
                ),
            )
        )

        def _analyze(req):
            arr = np.asarray(req.snapshot.array, dtype=np.float64)
            e_axis = next(ax for ax in req.snapshot.axes if str(ax.role).upper() == "E")
            x = np.asarray(e_axis.values, dtype=np.float64)
            y = np.mean(arr, axis=(0, 1)) * float(req.params.get("scale", 2.0))
            return {
                "result_kind": "curve",
                "title": "实验室平均能谱",
                "x": x,
                "y": y,
                "x_label": "E",
                "x_unit": e_axis.unit,
                "y_label": "Scaled Intensity",
                "y_unit": "counts",
            }

        ctx.extensions.register(
            EXT_SPECTRAL_ANALYSES,
            "lab_spec:mean_edc",
            _analyze,
            version="1.0",
            accepts=">=1,<2",
            entry="mean_edc",
            display_name="实验室平均能谱",
            metadata={
                "result_kind": "curve",
                "required_data_kinds": ["3d"],
                "required_axes": ["e"],
                "requires_selection": False,
                "schema": schema,
            },
        )


class _DownstreamAnalysisPlugin(BandScopePlugin):
    def activate(self, ctx):
        self.ctx = ctx
        self.received = []

        def consume(req):
            self.received.append(req.snapshot)
            return {"x": req.snapshot.axes[0].values, "y": req.snapshot.array * 2}

        def make_map(req):
            return {"result_kind": "map2d", "x": [3, 1, 0], "y": [-2, 0],
                    "x_label": "k", "x_unit": "1/A", "y_label": "E", "y_unit": "eV",
                    "value_label": "Slope", "value_unit": "counts/eV",
                    "data": req.params.get("data", [[7, 8], [9, 10], [11, 12]])}

        for name, kind, func, out in (("double", "1d", consume, "curve"),
                                      ("map", "3d", make_map, "map2d")):
            ctx.extensions.register(
                EXT_SPECTRAL_ANALYSES, "lab_next:" + name, func, entry=name,
                version="1.0", accepts=">=1,<2", display_name=name,
                metadata={"required_data_kinds": [kind], "result_kind": out},
            )


class _CustomCalibrationSolverPlugin(BandScopePlugin):
    """第三方定标求解器：只返回候选坐标与依据，可模拟轴长错误。"""

    def activate(self, ctx) -> None:
        def _solve(req):
            if req["params"].get("bad_length"):
                return {
                    "kind": "momentum",
                    "axes": {"X": np.array([0.0, 1.0])},
                    "units": {"X": "Å⁻¹"},
                    "evidence": {"note": "bad length"},
                }
            shift = float(req["params"].get("shift", 0.5))
            new_x = np.asarray(req["axes"]["X"], dtype=np.float64) + shift
            return {
                "kind": "momentum",
                "axes": {"X": new_x},
                "units": {"X": "Å⁻¹"},
                "evidence": {"shift": shift, "method": "anchor_shift"},
            }

        ctx.extensions.register(
            EXT_CALIBRATION_SOLVERS,
            "lab_calib:shift",
            _solve,
            version="1.0",
            accepts=">=1,<2",
            entry="shift",
            display_name="实验室平移定标求解器",
            metadata={"kind": "momentum"},
        )


class Stage4CExtensibilityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def _save_4d_npz(path: Path) -> Path:
        # 4D 数据：反向 kx、非均匀 ky、2 个可区分帧 (帧0=2.0, 帧1=6.0)
        vol = np.zeros((5, 6, 7, 2), dtype=np.float32)
        vol[..., 0] = 2.0
        vol[..., 1] = 6.0
        kx_rev = np.linspace(1.0, -1.0, 5)  # 反向轴
        ky_nonuni = np.array([-2.0, -1.2, -0.3, 0.1, 0.9, 2.5])  # 非均匀轴
        energy = np.linspace(-2.0, 0.0, 7)
        delay = np.array([0.0, 100.0])
        np.savez(path, data=vol, kx=kx_rev, ky=ky_nonuni, energy=energy, E_unit=["eV"], delay=delay)
        return path

    def test_external_analysis_results_validation_and_restored_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kernel = lifecycle.KernelRuntime(data_root=root / "data")
            kernel._register_kernel_services()
            spec = SpectralAnalysisPlugin()
            consumer = _DownstreamAnalysisPlugin()
            try:
                for ident, plugin in (
                    ("builtin.shell", ShellPlugin()), ("builtin.data", DataComputePlugin()),
                    ("builtin.canvas", CanvasPlugin()), ("builtin.workspace", WorkspacePlugin()),
                    ("builtin.display_controls", DisplayControlsPlugin()),
                    ("builtin.spectral_analysis", spec), ("builtin.export", ExportPlugin()),
                    ("builtin.persistence", PersistencePlugin()), ("lab_spec", _CustomSpectralAnalysisPlugin()),
                    ("lab_next", consumer),
                ):
                    kernel.activate_plugin_object(plugin, plugin_id=ident, version="2.0.0")
                ws = consumer.ctx.get_service(CORE_WORKSPACE)
                curves = consumer.ctx.get_service("builtin.spectral_analysis.curve_pages")
                export = consumer.ctx.get_service("core.export")
                persist = consumer.ctx.get_service("core.persistence")
                path = self._save_4d_npz(root / "sample.npz")
                loaded = kernel.services.lookup(CORE_DATA).load_source(str(path), activate=True, auto_open=False)
                # 删除源根页会关闭整份源，测试应删除原分析父页而保留同源的新父页。
                source_root = ws.create_page("builtin:home", source_id=loaded.source_id,
                                             open_view=False, activate=False)
                self.assertTrue(source_root.ok, source_root)
                home = ws.create_page("builtin:home", source_id=loaded.source_id,
                                      parent_page_id=source_root.page_id,
                                      params={"frame_index": 0}, open_view=False, activate=False)
                self.assertTrue(home.ok, home)

                def run(name, parent=home.page_id, **params):
                    return spec.runtime.run_external_analysis(name, parent, params=params,
                                                              open_view=False, activate=False)

                def values(pid):
                    read = curves.read_curve_axes(page_id=pid)
                    self.assertTrue(read["ok"], read)
                    return read["curves"][0]["y_data"]

                start = run("lab_spec:mean_edc", scale=3)
                self.assertTrue(start["ok"], start)
                pid = start["page_id"]
                with self.subTest("curve"):
                    np.testing.assert_array_equal(values(pid), [6] * 7)
                    self.assertEqual(curves.read_curve_axes(page_id=pid)["x_unit"], "eV")
                with self.subTest("export"):
                    target = root / "curve.npz"
                    written = export.export_page(pid, "npz", str(target))
                    self.assertTrue(written.ok, written)
                    with np.load(target, allow_pickle=False) as payload:
                        np.testing.assert_array_equal(payload["intensity"], [6] * 7)
                        self.assertEqual(payload["x_unit"].item(), "eV")
                        self.assertEqual(payload["y_unit"].item(), "counts")
                        self.assertEqual(payload["page_id"].item(), pid)
                        self.assertEqual(payload["source_id"].item(), loaded.source_id)
                with self.subTest("second analysis"):
                    twice = run("lab_next:double", pid)
                    self.assertTrue(twice["ok"], twice)
                    np.testing.assert_array_equal(consumer.received[0].array, [6] * 7)
                    self.assertEqual(consumer.received[0].axes[0].unit, "eV")
                    self.assertEqual(consumer.received[0].axes[1].unit, "counts")
                    np.testing.assert_array_equal(values(twice["page_id"]), [12] * 7)
                with self.subTest("map"):
                    image = run("lab_next:map")
                    self.assertTrue(image["ok"], image)
                    image_id = image["page_id"]
                    record = ws.get_page(image_id).provenance["params"]["map"]
                    self.assertEqual(record["value_label"], "Slope")
                    self.assertEqual(record["value_unit"], "counts/eV")
                    self.assertEqual(record["xlabel"], "k")
                    target = root / "image.npz"
                    self.assertTrue(export.export_page(image_id, "npz", str(target)).ok)
                    with np.load(target, allow_pickle=False) as payload:
                        np.testing.assert_array_equal(payload["intensity"], [[7, 8], [9, 10], [11, 12]])
                        self.assertEqual(payload["value_label"].item(), "Slope")
                        self.assertEqual(payload["page_id"].item(), image_id)
                        self.assertEqual(payload["source_id"].item(), loaded.source_id)
                    failed = spec.runtime.recompute_external_analysis(image_id, params_override={"data": [[1]]})
                    self.assertFalse(failed["ok"])
                    self.assertEqual(ws.get_page(image_id).provenance["params"]["map"], record)
                with self.subTest("validation"):
                    before = ws.get_page(pid).provenance["params"]
                    self.assertEqual(run("lab_spec:mean_edc", scale=200)["code"], "invalid_params")
                    bad = spec.runtime.recompute_external_analysis(pid, params_override={"scale": 200})
                    self.assertEqual(bad["code"], "invalid_params")
                    self.assertEqual(ws.get_page(pid).provenance["params"], before)
                with self.subTest("restore"):
                    recipe = str(root / "analysis.bsview.json")
                    saved = persist.save_recipe(recipe, page_id=pid)
                    self.assertTrue(saved.ok, saved)
                    before = {p.page_id for p in ws.list_pages()}
                    restored = persist.load_recipe(recipe)
                    self.assertTrue(restored.ok, restored)
                    new_curve, = [p for p in ws.list_pages()
                                  if p.page_id not in before and p.page_kind == "builtin:generic_curve"]
                    self.assertNotEqual(new_curve.parent_page_id, home.page_id)
                    record = new_curve.provenance["params"]["external_analysis"]
                    self.assertEqual(record["source_page_id"], new_curve.parent_page_id)
                    self.assertTrue(ws.delete_page(home.page_id).ok)
                    self.assertIsNone(ws.get_page(home.page_id))
                    self.assertIsNotNone(ws.get_page(new_curve.parent_page_id))
                    updated = spec.runtime.recompute_external_analysis(new_curve.page_id, params_override={"scale": 4})
                    self.assertTrue(updated["ok"], updated)
                    np.testing.assert_array_equal(values(new_curve.page_id), [8] * 7)
            finally:
                kernel.shutdown()

    def test_stage4c_slicing_spectral_and_calibration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            f4d = self._save_4d_npz(root / "sample4d.npz")
            kernel = lifecycle.KernelRuntime(data_root=root / "data")
            kernel._register_kernel_services()
            try:
                shell_p = ShellPlugin()
                data_p = DataComputePlugin()
                canvas_p = CanvasPlugin()
                ws_p = WorkspacePlugin()
                disp_p = DisplayControlsPlugin()
                crop_p = CropSelectionPlugin()
                slice_p = SlicingPlugin()
                spec_p = SpectralAnalysisPlugin()
                calib_p = CalibrationPlugin()
                ext_sampler = _CustomPathSamplerPlugin()
                ext_spec = _CustomSpectralAnalysisPlugin()
                ext_calib = _CustomCalibrationSolverPlugin()

                kernel.activate_plugin_object(shell_p, plugin_id="builtin.shell", version="2.0.0")
                kernel.activate_plugin_object(data_p, plugin_id="builtin.data", version="2.0.0")
                kernel.activate_plugin_object(canvas_p, plugin_id="builtin.canvas", version="2.0.0")
                kernel.activate_plugin_object(ws_p, plugin_id="builtin.workspace", version="2.0.0")
                kernel.activate_plugin_object(disp_p, plugin_id="builtin.display_controls", version="2.0.0")
                kernel.activate_plugin_object(crop_p, plugin_id="builtin.crop_selection", version="2.0.0")
                kernel.activate_plugin_object(slice_p, plugin_id="builtin.slicing", version="2.0.0")
                kernel.activate_plugin_object(spec_p, plugin_id="builtin.spectral_analysis", version="2.0.0")
                kernel.activate_plugin_object(calib_p, plugin_id="builtin.calibration", version="2.0.0")
                kernel.activate_plugin_object(ext_sampler, plugin_id="lab_slice", version="1.0.0")
                kernel.activate_plugin_object(ext_spec, plugin_id="lab_spec", version="1.0.0")
                kernel.activate_plugin_object(ext_calib, plugin_id="lab_calib", version="1.0.0")

                data = kernel.services.lookup(CORE_DATA)
                workspace = kernel.services.lookup(CORE_WORKSPACE)
                crop_svc = kernel.services.lookup(CROP_SELECTION_SERVICE)

                rec = data.load_source(str(f4d), activate=True, auto_open=False)
                self.assertTrue(rec.ok)
                home = workspace.create_page(
                    "builtin:home", source_id=rec.source_id, params={"frame_index": 0}, open_view=True, activate=True
                )
                self.assertTrue(home.ok)

                # --- 1) Slicing: 外部路径采样器 + 反向轴 + 非均匀轴 + 4D 帧切换 + 非法输出拒绝 ---
                sampler_ids = [s.sampler_id for s in slice_p.runtime.sampler_catalog.list_samplers()]
                self.assertIn("builtin.slicing:linear", sampler_ids)
                self.assertIn("lab_slice:weighted", sampler_ids)

                path_params = {
                    "path_nodes": [
                        {"x": 0.5, "y": -1.0, "label": "G"},
                        {"x": -0.5, "y": 1.5, "label": "K"},
                    ],
                    "sampler_id": "lab_slice:weighted",
                    "sampler_params": {"weight": 2.0},
                    "thickness": 0.2,
                    "frame_index": 0,
                }
                path_page = workspace.create_page(
                    "builtin:path_slice",
                    source_id=rec.source_id,
                    parent_page_id=home.page_id,
                    params=path_params,
                    open_view=False,
                    activate=False,
                )
                self.assertTrue(path_page.ok, path_page)
                snap_f0 = slice_p.runtime.path_provider.compute_render_model(
                    workspace.get_page(path_page.page_id), data, None
                )
                self.assertAlmostEqual(float(np.mean(snap_f0.array)), 4.0, places=5)  # 帧0=2.0 * weight 2.0
                self.assertGreater(ext_sampler.seen_requests[-1].coords["X"][0], ext_sampler.seen_requests[-1].coords["X"][-1])

                # 切换到第 1 帧（值为 6.0），采样结果应变为 6.0 * 2.0 = 12.0
                workspace.update_page_params(path_page.page_id, {"frame_index": 1})
                snap_f1 = slice_p.runtime.path_provider.compute_render_model(
                    workspace.get_page(path_page.page_id), data, None
                )
                self.assertAlmostEqual(float(np.mean(snap_f1.array)), 12.0, places=5)

                # 错误形状输出必须被拦截
                workspace.update_page_params(path_page.page_id, {"sampler_params": {"bad_shape": True}})
                with self.assertRaises(BandScopeError) as ctx_err:
                    slice_p.runtime.path_provider.compute_render_model(
                        workspace.get_page(path_page.page_id), data, None
                    )
                self.assertEqual(ctx_err.exception.code, ErrorCode.OUTPUT_VALIDATION_FAILED)

                # --- 2) Spectral analysis: 按语义发现、执行、生成通用曲线页、重算、不兼容页禁用 ---
                disc_home = spec_p.runtime.discover_external_analyses(home.page_id)
                self.assertEqual(len(disc_home), 1)
                self.assertTrue(disc_home[0]["available"], disc_home[0])

                run_res = spec_p.runtime.run_external_analysis(
                    "lab_spec:mean_edc", home.page_id, params={"scale": 3.0}, open_view=False, activate=False
                )
                self.assertTrue(run_res["ok"], run_res)
                curve_pid = run_res["page_id"]
                curve_page = workspace.get_page(curve_pid)
                self.assertEqual(curve_page.page_kind, "builtin:generic_curve")
                y_init = np.asarray(curve_page.provenance["params"]["base_curve"]["y_data"], dtype=float)
                np.testing.assert_allclose(y_init, 6.0, atol=1e-5)  # 帧0=2.0 * scale 3.0

                # 原地重算为 scale=5.0 -> y 应更新为 10.0
                recomp = spec_p.runtime.recompute_external_analysis(curve_pid, params_override={"scale": 5.0})
                self.assertTrue(recomp["ok"], recomp)
                y_recomp = np.asarray(workspace.get_page(curve_pid).provenance["params"]["base_curve"]["y_data"], dtype=float)
                np.testing.assert_allclose(y_recomp, 10.0, atol=1e-5)

                # 在 1D 曲线页上发现分析 -> 不兼容且给出明确原因
                disc_curve = spec_p.runtime.discover_external_analyses(curve_pid)
                self.assertFalse(disc_curve[0]["available"])
                self.assertTrue(bool(disc_curve[0]["unavailable_reason"]))

                # --- 3) Calibration: 候选求解 + 取消/轴长不符/旧代次保护 + 确认提交与选区重映射 ---
                calib_events: List[Dict[str, Any]] = []
                kernel.events.subscribe(EVENT_CALIBRATION_APPLIED, lambda p: calib_events.append(dict(p)))

                # 先在 home 页加一个选区，方便检验定标提交前后选区保护/重映射
                add_sel = crop_svc.commit_selection_update(
                    home.page_id,
                    op="add",
                    bounds=[-0.5, 0.5, -1.0, 1.0, -1.5, -0.5],
                    view_id=home.view_id,
                )
                self.assertTrue(add_sel["ok"], add_sel)
                orig_x = np.array(next(a.values for a in data.list_axes(rec.source_id) if a.role == "X"))

                # 3a) 取消提交 -> 坐标不变、无事件
                cand = calib_p.runtime.solve_with_solver("lab_calib:shift", source_id=rec.source_id, params={"shift": 0.5})
                cancel_res = calib_p.runtime.commit_solver_candidate(cand, confirmed=False, page_id=home.page_id)
                self.assertFalse(cancel_res["ok"])
                self.assertEqual(cancel_res["code"], ErrorCode.CANCELLED.value)
                np.testing.assert_allclose(next(a.values for a in data.list_axes(rec.source_id) if a.role == "X"), orig_x)
                self.assertEqual(len(calib_events), 0)

                # 3b) 轴长不符 -> 拒绝且不改坐标
                bad_cand = calib_p.runtime.solve_with_solver("lab_calib:shift", source_id=rec.source_id, params={"bad_length": True})
                bad_res = calib_p.runtime.commit_solver_candidate(bad_cand, confirmed=True, page_id=home.page_id)
                self.assertFalse(bad_res["ok"])
                self.assertEqual(bad_res["code"], ErrorCode.OUTPUT_VALIDATION_FAILED.value)
                np.testing.assert_allclose(next(a.values for a in data.list_axes(rec.source_id) if a.role == "X"), orig_x)

                # 3c) 确认合法提交 -> 坐标平移 +0.5，发出 builtin.calibration.applied 事件
                ok_res = calib_p.runtime.commit_solver_candidate(cand, confirmed=True, page_id=home.page_id)
                self.assertTrue(ok_res["ok"], ok_res)
                new_x = np.array(next(a.values for a in data.list_axes(rec.source_id) if a.role == "X"))
                np.testing.assert_allclose(new_x, orig_x + 0.5, atol=1e-6)
                self.assertEqual(len(calib_events), 1)
                self.assertEqual(calib_events[0]["solver_id"], "lab_calib:shift")

                # 3d) 再次提交旧代次候选 cand -> 被 REVISION_CONFLICT 拒绝且坐标不再二次平移
                stale_res = calib_p.runtime.commit_solver_candidate(cand, confirmed=True, page_id=home.page_id)
                self.assertFalse(stale_res["ok"])
                self.assertEqual(stale_res["code"], ErrorCode.REVISION_CONFLICT.value)
                np.testing.assert_allclose(next(a.values for a in data.list_axes(rec.source_id) if a.role == "X"), orig_x + 0.5, atol=1e-6)
            finally:
                kernel.shutdown()


if __name__ == "__main__":
    unittest.main()
